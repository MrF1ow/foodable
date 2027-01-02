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

## Files

| file          | what                                                                                                                                               |
| ------------- | -------------------------------------------------------------------------------------------------------------------------------------------------- |
| `seed.sql`    | one household: owner, admin, member, a person with no household; foods, fridge, groceries, recipes, meals, notices                                 |
| `clock.sql`   | the frozen clock for SQL (`now()`, `now_utc()`), deterministic `gen_random_uuid()` defaults and the pinned `TimeZone` (UTC); parity databases only |
| `calls.ts`    | every call the recorder makes: at least one success and one refusal per tool                                                                       |
| `domains.ts`  | the api domain of each tool (goldens keep `tool_schemas.json` per domain)                                                                          |
| `record.ts`   | `bun run parity:record`, retired: prints why and exits 2                                                                                           |
| `fixtures.ts` | `bun run parity:fixtures`, retired the same way                                                                                                    |

## The database's timezone

`to_jsonb` and `::text` print every `timestamptz` in the session's `TimeZone`, and a Postgres cluster takes that from the `TZ` of the host that ran `initdb`. So the parity database pins it: `alter database … set timezone = 'UTC'` in `clock.sql`, again in `database.ts` (database settings are not copied from a template), and a recording made in New York, Tokyo or on a UTC runner is byte-identical. The goldens show a row's time as `+00:00`, never `[local hh:mm]`. **The Python replay must pin its database the same way** (`alter database … set timezone = 'UTC'`), or its rows print in the host's zone and fail the gate.

## Call specs

`calls.ts` is data, so the Python replay reads the same calls from the goldens.
A call also carries `as` (who: `owner`, `admin`, `member`, `household` the bot's token, `nohome` a person with no household), `expect`, `flags` (`"off"` runs it with every flag at production's default, sharing off) and `switches`, see "The delete switches". A value in an argument is plain JSON or one of four forms:

- `{"$id": ["food", 3]}` the seed id `00000000-0000-4000-8000-<kind><n>`. Kinds, in order: `user household store section location food fridge line recipe ingredient plan meal mealitem notification share rule water weight override rulep client movement dismissal action allergen dislike planrule import`; `<kind>` is the 1-based index as two hex digits, `<n>` ten hex digits. The list is positional (`pg_temp.u()` in `seed.sql`, `SEED_KINDS` in `apps/web/tests/parity/spec.ts` and in `apps/api/tests/support/parity_replay.py`), so `plan` and `planrule` keep their slots after the week plan's tables were dropped: removing one would renumber every id after it and the goldens name those ids. The seed has no plan rows; `plan` survives only as the prefix of the one goal-day row, and no call names either kind.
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

A call can run under a different setting. `switches: { household: "off" }` turns the household's Off; `switches: { person: "on" }` turns the acting person's own On. The recorder sets it with plain SQL before the call's first snapshot and puts the seed's value back after its last (as the retired TS recorder did), so the switch is never one of the rows a call changed; the Python replay does the same two statements:

```sql
-- household "off", and back
update public.households set household_preferences = jsonb_set(coalesce(household_preferences, '{}'::jsonb), '{agents.destructive_allowed}', 'false'::jsonb);
update public.households set household_preferences = household_preferences - 'agents.destructive_allowed';
-- person "on" (the acting person), and back to the seed's value (true for the owner, false for everyone else)
update public.household_members set agents_can_delete = true where user_id = <her id>;
```

Recorded under the household's switch Off (the section "the household's delete switch Off" in `calls.ts`): every one of the 27 guarded tools the TS server had, called by the owner on a row that is there, answers `AGENT_ACTIONS_OFF_TEXT` as a tool error and writes nothing, not even an `agent_actions` row; `list_notices` shows no notification as dismissable for everyone; and `/settings/ai-connections` is recorded for every signed-in viewer (`settings/ai-connections/household-off.<viewer>.html`). An admin or member who is let through a guarded tool does it with her own switch On (`person: "on"`), since the seed has it Off. `upsert_food` was guarded later, only for an edit that takes something away (archiving a food, taking off an allergen or an alias): the recording holds none, so `GUARDED_SINCE_RECORDING` (`apps/web/tests/parity/golden-files.ts`) leaves it out of these checks and `apps/api/tests/core/test_guard.py` pins its refusals and undo.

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

Text the app's source writes with a date in it stays as written: both normalizers keep a list of such messages (`SOURCE_TEXT` in `apps/web/tests/parity/normalize.ts`, `_SOURCE_TEXT` in `apps/api/tests/support/parity_normalize.py`), for example `with an offset such as "2026-01-05T08:30:00+02:00".` (`apps/api/foodable_api/domains/profile/service.py`).

## Viewers

Five recorded for `tools/list` and `resources/list`: `household` (the bot token), `owner` (widgets on, goals set), `admin` (no goals, alcohol off, caffeine hidden), `member` (widgets off, a Chicago day, kilograms), `flags-off` (the owner with `mcp-share-links` off, as production runs).

What a tool answers also follows the person, so the admin and the member make calls that read their own state: the admin logs and edits a meal and reads her totals, goals and trends (the no-goals text, `has_goals: false`, `hidden_nutrients: ["caffeine"]`, no drink unit); the member starts a meal import (widgets off) and logs a meal (her goals, her progress).

## What a recording writes

What the retired tool recorder wrote (each protocol era ran in its own process), and the api's `test_parity.py` reads:

| path under `apps/api/tests/parity/goldens/` | holds                                                                                                                                                                                                                                                                                                                                                                       |
| ------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `<tool>.json` (102)                         | the tool's `tools/list` entry for each of the five viewers (`null` where that viewer does not have the tool), and every call: `as`, `expect`, `flags` and `switches` where it runs under them, the `spec`, the resolved `args`, the `outcome` (`result` or `error`) and the `rows` it changed (`inserted`, `updated` as `{key, changes: {column: [from, to]}}`, `deleted`)  |
| `lists/<viewer>.json`                       | the viewer's whole tool list (names in order, size in characters), `resources/list`, and every `resources/read` (a widget as its hash and size, a text resource in full)                                                                                                                                                                                                    |
| `domains/<domain>/tool_schemas.json`        | each tool's advertised `inputSchema` and `outputSchema`, per token kind (`household`, `user`)                                                                                                                                                                                                                                                                               |
| `oauth/discovery.json`                      | the six discovery documents, `/register` (accepted, a redirect outside the allowlist, a body that is not JSON) and a browser's `OPTIONS /register` preflight, each as `{status, headers, body}`: the body is the raw text the server wrote (key order and all), the headers are `content-type`, `cache-control`, `vary` and `access-control-*`, asked from a browser origin |
| `oauth/token-use.json`                      | every access token at the end of a run, secret as a short hash: its `last_used_at`, which the bearer check stamps as a session opens (outside any one call's rows)                                                                                                                                                                                                          |
| `protocol/envelope.json`                    | what the 2026-07-28 era adds to every result's `_meta` (the server's identity), kept out of each outcome                                                                                                                                                                                                                                                                    |
| `protocol/handshake.json`                   | the raw answer to the handshake, per era: `initialize` (2025-11-25: `protocolVersion`, `capabilities`, `serverInfo`, `instructions`) and `server/discover` (2026-07-28: `supportedVersions`, `capabilities`, `instructions`, `resultType`, `ttlMs`, `cacheScope`, `_meta`); `instructions` is `SERVER_INSTRUCTIONS` byte for byte                                           |
| `protocol/lists.json`                       | what each `tools/list`, `resources/list` and `resources/read` carries besides its entries (`resultType`, `ttlMs`, `cacheScope`, `_meta`), grouped by the viewers it went to                                                                                                                                                                                                 |

A value both protocol eras agree on is stored once; one they disagree on is stored as `{"by_era": {...}}`. Today none disagrees, except each call's `envelope`: the fields of its result besides the tool's payload (`content`, `structuredContent`, `isError`, `_meta`), which the 2026-07-28 era adds `resultType: "complete"` to (`null` for a JSON-RPC error, which `outcome` holds).

**What an agent is shown keeps the server's own key order.** The MCP client reorders keys and drops fields it does not know, so the recorder read each answer off the wire before the client saw it (`mcp-driver.ts`). A tool's `tools/list` entry, its `inputSchema` and `outputSchema` (so `inputSchema.properties` lists a tool's arguments as the server does: `add_fridge_item` starts `location_id, kind, amount`), the `resources/list` entries, the handshake and the list envelopes are written in that order. Everything else in a golden has sorted keys (`canonical()` in `goldens.ts`; `ordered(…)` marks the parts that keep the server's). A port is byte-equal to them or it is not. `serverInfo.version` is `package.json`'s version, so a release PR re-records the goldens.

A call's `rows` come from a snapshot of every table before and after it, minus infrastructure no tool reports (rate limits, bans, login handshakes, the flag tables; `EXCLUDED` in `apps/api/tests/support/parity_replay.py`). `tool_analytics` rows are kept without `invoked_at` and `duration_ms` (the real clock), and `oauth_tokens` with the stored token hash shown shortened. A person's `last_seen_at` is left out (the site middleware stamps it on a web request, not a tool).

## The seams

- `apps/web/src/view/lib/clock.ts`: `now()` is the wall clock unless `FOODABLE_PARITY_NOW` is set to an instant. Timers (deadlines, TTL caches, rate-limit windows, cookie expiry) keep the real clock.
- `apps/web/src/view/lib/ids.ts`: `newId()` is `crypto.randomUUID()` unless `FOODABLE_PARITY_IDS` is exactly `1`, and then `uuid5("887d0ea7-3a11-5c73-9e62-07b97e42f916", "<call>#<n>")`; `secretBytes(n)` does the same for a share link's and an invite's token. The recorder calls `setParityCall(i)` before call `i`.
- SQL: `clock.sql` shadows `now()` and `gen_random_uuid()` in the parity database only (see the file). The production statements are unchanged. A row whose id has version nibble `0` was named by that default, not by `newId()`; the recorder prints the tables where that happens (none today).

**Only in a test or a parity run.** A seam is honoured only when the process is a test (`bun test` sets `NODE_ENV=test`) or a parity run (the scripts set `FOODABLE_PARITY_RUN=1`), and never when `APP_ENV` or `NODE_ENV` is `production` (the images set them). In the service the variables are ignored, and `apps/web/src/index.ts` refuses to start when one is set (`apps/web/src/view/lib/parity-seams.ts`): ids and share-link and invite tokens that repeat after every restart would collide and be guessable. The api keeps the same rule for its own seam variables (`apps/api/foodable_api/core/clock.py`).

**The exception: SQL functions pinned to `search_path = ''`.** `clock.sql` shadows `now()` in the `public` schema, which a `SECURITY DEFINER` function with an empty `search_path` never reads: its `now()` is `pg_catalog.now()`, the real clock. Today that is `rotate_household_mcp_token` (`household_mcp_tokens.issued_at`, `db/migrations/20260919140100_household_mcp_token.sql`) and `sync_auth_user_to_public_users` (`20261101120000_users.sql`). No recorded call reaches either, and the migrations stay untouched; a recording that adds a call to one would carry the real time in that column, so its golden must be made without that column or `clock.sql` must replace the function.

Ids a writer names (rather than the column default) matter wherever a reader orders by `created_at, id`: meals, meal items, goal days, water, weight and share links now pass `newId()`; every other writer already named its ids.

## Checks that guard the recordings

`apps/web/tests/parity/`: `goldens.test.ts` (what is recorded, and that every clock placeholder keeps its form), `normalize.test.ts` (distinct written forms of one instant stay distinct), `fixtures.test.ts`, `calls.test.ts` (every tool has an ok and a refused call, the person rule, the role rules and the household's Off state), and `docs.test.ts` (this README names every SQL function that escapes the clock seam, and the foodable-test skill names the parity commands). `apps/web/src/view/lib/parity-seams.test.ts` pins where the seams may work.
