# The MCP server (`/mcp`)

Read this before touching `apps/api/foodable_api/core/mcp*.py`, `core/tool_context.py`, `core/analytics.py`, a domain's `tools.py` or `schemas.py` tool specs, `apps/api/tests/mcp/`, or the FastMCP pin in `apps/api/pyproject.toml`. The short version is in `apps/api/CLAUDE.md` ("MCP").

The api serves `/mcp` with FastMCP 4, pinned to an exact version (`fastmcp==` in `pyproject.toml`): 4.x changes fast, so a bump is its own change, tested in both eras. It replaced a TypeScript server on the MCP TypeScript SDK, and every answer it gives was recorded from that server and is held to it (see "Parity with the TS server").

## One endpoint, two protocol eras

One stateless `FastMCP("Foodable")`, built once by `build_mcp` in `core/mcp.py` (its identity follows each request's origin), answers both revisions at `POST /mcp`:

- `2026-07-28`: a per-request `_meta` envelope, `server/discover`, no protocol-level sessions, and `Mcp-Method` / `Mcp-Name` routing headers checked against the body.
- `2025-11-25`: a per-request `initialize`, stateless HTTP.

The MCP routes are added to the root FastAPI app (not mounted), so `POST /mcp` answers without a redirect. Before a request reaches FastMCP, `core/mcp_entry.py` gives the answers the TS route gave for a bad request (405 for another method, 415 for a Content-Type that is not JSON, 406 for a bad Accept, `Parse error: Invalid JSON`, the era's envelope errors), and the auth gate runs before any of that reads the body (see Auth).

The handshake (`tests/mcp/test_identity.py`): capabilities are exactly `tools` and `resources`, `listChanged` is `false` (the endpoint is stateless and refuses GET, so no channel could deliver a change), the instructions are `SERVER_INSTRUCTIONS` (`core/mcp_instructions.py`), and `serverInfo` carries the name, version, title and three icons under the request's origin (`favicon.ico` and the light and dark tiles, `/brand/icon-{light,dark}.svg`). The origin comes from `core/origin.py`: `PUBLIC_ORIGIN` when set (then `X-Forwarded-*` is ignored), else the request's forwarded headers or `Host`.

Never use per-session state (`ctx.set_state`, `get_state`), elicitation or sampling in a tool: on a `2026-07-28` connection they are lost or raise. A test scans for them.

## Auth

The gate on `/mcp` runs, in order: a client banned for repeated auth failures gets 429 before its token is read; a missing or bad bearer gets 401 with the `resource_metadata` link (and a strike); a good one is counted against its per-minute budget (`core/rate_limit.py`). `core/auth/bearer.py` resolves the bearer: an OAuth access token is an `oauth_tokens` row found by its sha256, living an hour beside a 30-day refresh token that a refresh spends along with the access token issued with it; Sign out everywhere ends both (the OAuth 2.1 server in `core/auth/oauth.py`: `/register`, `/authorize`, `/approve`, `/token`, PKCE S256, the redirect allowlist plus `ALLOWED_REDIRECT_URIS`), and the household bot token (`nt_hh_…`) is found by its sha256. Discovery documents (`core/auth/discovery.py`) are served at the root, with and without the `/mcp` path suffix.

The resolved viewer (`McpViewer`) carries the actor and the OAuth client. Inside a tool, `current_context()` (`core/tool_context.py`) gives the person rules every tool shares: `actor_user_id` resolves a `user_id` argument (a person's token acts for itself, a read may name a peer; the household token must name a member), and `write_user_id` and `own_person_id` keep every write on the person the agent acts for (`target_member` or another member's `user_id` is refused with nothing written). The one door into another member's log is a recipe log (`log_recipe_for_people`, and `cook_recipe` for the members in `portions_by_member`), which checks `require_household_member_id` instead: any household member may be named, whatever the role. The household token acts as the owner. `ctx.analytics(name, handle)` (`core/analytics.py`) times the call and writes one `tool_analytics` row; its `outcome` callback says whether a structured result is a failure (`destructive_outcome` for guarded tools).

## How a tool is registered

Each domain's `tools.py` has a `register(mcp)` that `registry.py` calls, and each tool is one line:

```python
mcp.add_tool(LOG_WATER_SPEC.tool(LogWaterArgs, log_water))
```

- The **spec** (`ToolSpec`, built by `tool_spec` in the domain's `schemas.py`) is what the TS server advertised: title, description, annotations, `_meta`, and the input and output JSON schema **per token kind**. Thirty tools take a required `user_id` for the household token and not for a person, so the advertised schema is picked by the caller's token kind (`RecordedTool` in `core/mcp.py`); FastMCP's own `_meta.fastmcp` key is never sent.
- The **arguments model** (pydantic, in `schemas.py`) validates the call. Unknown arguments are ignored (zod's `z.object` did; never set `extra="forbid"`), types follow pydantic's lax mode, and each argument keeps the TS value rules through `core/zod.py`. The viewer's recorded `required` list is enforced on top.
- The **handler** is thin: it reads `current_context()`, calls the domain's service and returns text, or a `ToolResult` with `structuredContent` for a widget tool. A destructive one calls a service function that writes through `run_destructive` (`core/guard.py`).
- **Errors** read as TS's did: text only, no `structuredContent`. A refused argument is `Input validation error: Invalid arguments for tool <name>: <path>: <message>`; an `ApiError` or any other exception is `Error: <message>`; a guard refusal is the result the handler returns.
- **Flags and widgets**: `gate="<flag>"` keeps a tool out of `tools/list`, and refuses it by name, while the flag is off for the viewer. `widget_meta=` adds `_meta.ui.resourceUri` and `openai/outputTemplate` only for a person with widgets on, and `widget_needs_goals=True` also requires goals (`log_meal`, `log_recipe_portion`, `update_meal`). `ViewerToolsMiddleware` in `core/mcp.py` decides both per request, from one server instance.

`tools/list` and `resources/list` are sorted by `TOOL_ORDER` and `RESOURCE_ORDER` in `core/mcp_order.py` (the TS registration order). Resources are the 13 widgets (`ui://widget/v2/<file>`, `core/mcp_widgets.py`, read from `packages/widgets/dist/`, so run `bun run widgets:build` before serving them) plus `nutrition://weekly-summary` and `household://weekly-digest`.

## The tool list and its snapshot

`apps/api/tests/snapshots/tools-list.snapshot.json` pins the names and order of `tools/list` with every flag on: 104 tools. With every flag off it is the same list less the four `mcp-share-links` tools (100), which is what production lists until the owner switches that flag on in Settings › Flags. `tests/mcp/test_snapshot.py` holds both lists, `TOOL_ORDER` and the size budget. The snapshot is a contract: a PR that changes it says so in its **Contracts** section.

The size budget is `TOOLS_LIST_MAX_CHARS` (237,503 characters of `JSON.stringify(tools)`) with every flag on, the same in both eras. It is the household token's list, which is what `tests/mcp/test_snapshot.py` measures. The list now measures 237,379 for its 104 tools, so 124 characters are free: `get_food`'s `score` and `score_label` took 116 of the 240 that were left. A tool or a description that grows the list is measured against it before the PR, and the characters it takes are said in the PR.

### Adding, renaming or removing a tool

Every tool today was ported from the TS server, and the suite holds the tool list to that server's recording in several places. None of them can be re-recorded (the recorder is gone) and none is edited by hand, so **ask the owner before writing the tool**, with this question, filled in:

> Adding `<tool>` (`<domain>`, `<what it does>`) changes the MCP tool list, which these tests hold to the TypeScript recording: `tests/mcp/test_snapshot.py` (104/100 tools, `TOOLS_LIST_MAX_COUNT`, `TOOLS_LIST_MAX_CHARS`), `tests/mcp/test_entry.py` (the recorded legacy `tools/list`), `tests/parity/test_parity.py` (registry equals `PORTED`, a golden per ported tool, the five viewers' recorded lists), `tests/parity/test_argument_kinds.py`, and the web's `apps/web/tests/parity/calls.test.ts` and `apps/web/tests/parity/goldens.test.ts`. Which do you want: (a) mark it as an api-only tool that those recorded-list checks leave out, raise the counts and the size budget by its size, and pin it in `tests/domains/<domain>/test_tools.py`; (b) new goldens written from the api's own answers, for you to review; or (c) no new tool?

Renaming or removing a tool needs the same question: it moves the same pins, and removing one also retires its goldens. Wait for the answer; (a) and (b) both change test harness code, which is part of the PR.

The tool itself, once the owner has said how it is tested:

1. **Arguments** in the domain's `schemas.py`: a pydantic model on `ToolArgs`, `PersonArgs` (it takes `user_id`) or `NutritionWriteArgs` (`user_id` and `target_member`), with `core/zod.py`'s types (`ZodString`, `CoerceNumber`, `ZodUuid`) so it coerces and refuses as the other tools do.
2. **Spec** in the same file: `tool_spec(name, title=…, description=…, annotations=…, household={…}, user={…})`. There is no recording to copy, so write the JSON schemas by hand, one per token kind, each `{"inputSchema": …, "outputSchema": None}` (an output schema only for a tool that returns `structuredContent`). An input schema is `{"type": "object", "$schema": "https://json-schema.org/draft/2020-12/schema", "properties": …}` with one property per model field (same name, type and description). For a tool that acts for a person, the household kind adds `user_id` (`type` string, `minLength` 1, "Member to act as. Writes: owner only; reads: any member.") and `"required": ["user_id"]`; the user kind has the same `user_id` as optional ("Household member to read. Writes still require this to match the signed-in user."). `get_goal_progress`'s spec in `domains/goals/schemas.py` is the pattern (with an output schema), and `tests/domains/goals/test_tools.py` its tests.
3. **Handler and registration** in `tools.py`: a thin handler on `current_context()` and `ctx.analytics("<name>", handle)`, then `mcp.add_tool(SPEC.tool(Args, handler))` in `register` (`gate=` for a flag, `widget_meta=` for a widget). A destructive tool writes through `run_destructive`, gets a `TOOL_ACTIONS` entry in `core/permissions.py` and a scenario in `tests/core/test_guard.py`.
4. **The list:** the name in `TOOL_ORDER` (`core/mcp_order.py`) and in the snapshot (`tests/snapshots/tools-list.snapshot.json`), at the same place. A tool behind `mcp-share-links` also joins `SHARING_TOOLS` in `test_snapshot.py`.
5. **The owner's answer**, applied to every test the question names. For (a) that is a set of api-only tool names beside `PORTED` in `tests/support/parity_ported.py` (the tool is not added to `PORTED`, which is the ported set), which `test_parity.py` accepts in its registry check and drops from each viewer's list, `test_entry.py` drops from the api's legacy `tools/list` before comparing it with the recording, and the web's `calls.test.ts` and `goldens.test.ts` drop from the snapshot; plus the new counts (104 and 100 for one ungated tool, and `TOOLS_LIST_MAX_COUNT`) and `TOOLS_LIST_MAX_CHARS` raised by the new tool's size, which the size test prints when it fails.
6. **Its tests** in `tests/domains/<domain>/test_tools.py` (create it when the domain has none: only `foods`, `goals`, `household`, `kitchen`, `nutrition` and `recipes` have one today), and the tool count where the docs name it (`grep -rn "104\|100 " docs CLAUDE.md SECURITY_MODEL.md .claude/skills`).

Check it with `bun run api:test tests/mcp tests/core/test_mcp.py tests/parity tests/domains/<domain>`, `bun run test apps/web/tests/parity apps/web/src/copy/agent-prompts.test.ts`, then `bun run api:lint`.

- `list_notices` is the person's stored inbox (it syncs first). Data-quality marks come with their item (`get_recipe`, `get_food`).
- Nutrition writes also accept an optional `target_member` (MCP only), for the acting person only.

## Testing both eras

- `bun run api:test tests/mcp` drives both eras in-process over HTTP (`tests/support/mcp.py`): `test_http.py` (both eras, discover, no redirect), `test_gate.py` (the auth gate), `test_entry.py` (the answers before a server), `test_identity.py` (the handshake), `test_resources.py` (resources and widget reads), `test_snapshot.py` (the list).
- `tests/core/test_mcp.py` proves the mechanism (recorded schemas, per-viewer lists, hidden tools) on three sample tools.
- `tests/domains/<name>/test_tools.py` covers a domain's tool rules where it exists (`foods`, `goals`, `household`, `kitchen`, `nutrition`, `recipes`); the other domains' tools are covered through their services (`test_service.py`), `tests/mcp` and the parity replay.
- For a real client, `bun run inspect` opens the MCP Inspector, and `bun run e2e:agent` drives the Grok CLI (only when asked; see the `foodable-test` skill).

## Parity with the TS server

`tests/parity/test_parity.py` replays every call recorded from the TS server (`tests/parity/goldens/<tool>.json`, one file per tool, plus `tool_schemas.json` per domain and the recorded `tools/list` for five viewers) in both eras, against a database seeded from `scripts/parity/seed.sql` at a frozen Monday instant, and compares the normalized answers. `bun run api:test tests/parity/test_parity.py -k "water or weight"` runs one domain's calls. Where the recordings came from, and the call spec format, is `scripts/parity/README.md`.

- **The seams.** In a parity run, `core/clock.py` answers one frozen instant and `core/ids.py` mints `uuid5("<call index>#<n>")` ids, so a replay mints the ids the recording did. They take effect only in tests and parity runs; `create_app` refuses them anywhere else.
- **Normalized forms** (`tests/support/parity_normalize.py`): an id a recorded call minted is `{{id:<call>/<n>}}` (or `{{id:<call>/db<k>}}` for a database default), named by the minting call's stable id; any other unknown id is `{{id:N}}` by first sight; times are `{{ts:±Nd HH:MM:SS|<form>}}`, dates `{{date:±N}}`; the content digest in an `auto:` or `import:` key stays raw; an export link's HMAC is `{{hmac}}`. So a swapped or invented id, or a wrong key, fails.
- **The recorder is gone.** `parity:record` and `parity:fixtures` refuse: the TS server they drove was removed. The goldens are the contract; never edit one by hand. A tool whose recorded answer has to change, or a new tool with no recording, needs the owner's decision on how its golden is made. Calls appended to `scripts/parity/calls.ts` went before its trailing removal sections, so earlier calls kept their index.
- `EXPECTED_FAIL` and `PARTLY_UNREPLAYED` in `parity_ported.py` name the few recorded calls that cannot answer as recorded yet, each with why; an expected failure that starts matching fails the run, so its entry is removed then.
- Tests that compared the api with the live TS server now replay its recorded answers (`tests/support/ts_recorded.py`, `tests/fixtures/ts_answers/`). `ts_recorded._snapshot` leaves out columns the recorded schema did not have (`meals.log_batch_id`, `meal_items.recipe_version`), so a column added after the recording does not change a frozen digest; the parity call goldens gain those keys when they are re-recorded.
- An argument the api added after the recording (`through` on `log_meal` and `log_recipe_portion`, `scope` on `delete_meal`) is listed in `API_ONLY_ARGUMENTS` (`tests/parity/test_argument_kinds.py`): it is held out of the comparison with the TS arguments and checked to be present in the api's schema. The recorded tool descriptions and `tools/list` goldens carry it, and `TOOLS_LIST_MAX_CHARS` (`tests/mcp/test_snapshot.py`) grew with them.

## Answering as the TS server did

An agent must see the same answer it saw before the split, so the api reads and prints values with JavaScript's rules, not Python's:

- `core/js_number.py`: `Number(value)` (zod's coercion: `"1e3"`, `"0x10"`, `" 7 "`, `[250]` and `true` are numbers), `String(n)` (`1e+21`, `-0` as `0`), `Math.round` (halves toward +infinity).
- `core/js_date.py`: `Date` arithmetic and parsing on millisecond numbers (years past 9999, `Date.UTC`'s 0–99 rule, `toISOString`).
- `core/js_text.py`: `String.prototype.trim` (it takes U+FEFF, keeps U+001C–U+001F) and UTF-16 `.length`.
- `core/tz.py`: zone names and offsets as Bun's `Intl` reads them, from the `tzdata` package pinned in `pyproject.toml` to the tz release of Bun's ICU, never the system's zone files. A Bun upgrade that changes ICU's tz release changes that pin too.
- `core/zod.py`: `CoerceNumber` and the other argument types, with zod's checks in zod's order and zod's refusal texts.
- Sums fold left (as `reduce` does), never `sum()`, which compensates; regexes use JavaScript's semantics (`re.ASCII` for `\d`, `\s`, `\b`), never Python's Unicode defaults. `tests/core/test_js_text.py` scans the api so neither comes back.
