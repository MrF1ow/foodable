# apps/web

The household web app: Bun and Hono, server-rendered pages, plain browser JS and Turbo. It opens no database, keeps no session of its own and decides no permission: every page and form reads and writes through the Python api (`apps/api`) with the typed client in `packages/contract`, and renders what comes back. The root `CLAUDE.md` rules apply here too; this file adds what is specific to the web.

The app runs, and its tests run, with this folder as the working directory; the root scripts take care of it (`bun run start`, `bun run dev`, `bun run test`). It reads `./src` and `./public`, and `API_URL` (default `http://localhost:8000`) says where the api is: start the api first, or every app page is the error page.

## Layout

- `src/index.ts`: the Hono app (security headers, CORS, body limit, access log, static assets, `/health`, `/healthz`, `/readyz`, which waits on the api's `/readyz`) and the server.
- `src/web/api.ts`: the one way to the api. `webApi(c)` is a per-request client carrying the browser's cookie, the visitor's address as the web resolved it (`src/client-ip.ts`, Cloudflare included) and a request id; every `Set-Cookie` the api answers is relayed to the browser. A refusal is `ApiCallError` (the problem+json body); an unanswered failure reaches `api-failure.ts`. `src/web/api-handoff.ts` hands the OAuth paths and export downloads to the api when a request for one reaches the web without Caddy.
- `src/web/middleware.ts`: who is asking, as `GET /api/v1/me` says (person, household, role, `allowed_actions`, ui flags). No live session is the sign-in page; no household is the create-household or no-household gate.
- `src/web/views-api.ts`, `kitchen-api.ts`, `household-api.ts`, `settings-api.ts` and the `loaders*.ts`: the api reads a page needs, mostly one composite view per page (`/api/v1/views/...`) with the viewer embedded.
- `src/view/`: turns api answers into the shapes the page builders read (pure, no api). `src/view/lib/`: pure helpers the pages render with (quantities, units, time zones, CSV, flags' names and fallbacks); the chat widgets inline some of them (`@inlinets`), so they keep no runtime imports.
- `src/web/routes/`: one Hono sub-app per area. `src/web/pages/` and `pages/v2/`: page builders. `src/web/components/v2/`: the `fd-` components. `src/web/shell.ts` (head, theme, `renderBarePage`, the gate pages) and `shell-v2.ts` (the shell). `src/web/client/` is plain browser JS concatenated as `/app.js`, `client/v2/` as `/app-v2.js`. `src/web/form.ts` parses forms. `src/copy/` holds the user-facing words.
- `public/`: `app/` stylesheets, `brand/`, `fonts/`, icons, and the generated `login.html` (`bun run gen:all`; never hand-edit it).
- `scripts/`: the dev and check tools (`dev-db.ts`, `nav-check.ts`, `app-preview.ts`, `widget-harness.ts`, `e2e-agent.ts`, `flicker-check.ts`, `preview-diff.ts`, `gen-login.ts`).
- `tests/db/`: tests against a real api on a throwaway database (`tests/support/real-api.ts`). `tests/parity/`: the page goldens and the parity tooling.

## Rules

- **Ask the api, render the answer.** A rule, a permission check or a computed value the page shows belongs in the api; the web copies fields, it does not derive them. Show or hide a control by `allowed_actions` and the view's flags, never by reading a role.
- **Flags.** The api evaluates every flag; the web reads the viewer's `ui` flags from the api's answer. `FLAGS` in `src/view/lib/flags.ts` keeps only the names and fallbacks; a new flag is added in the api's registry first.
- **Errors.** Handle the codes a route expects (a 422 rendered in place, a 404 or 409 answered as the form always answered it) and let the rest reach `apiFailureResponse`; a slow api is `ApiUnavailableError`, never a page that hangs.
- **Pages use the `fd-` components** and never hand-write sheets, rows or banners; read `docs/agents/app-styling.md` before page markup and `docs/agents/web-app.md` before routes, the login page or Turbo opt-outs.
- **New api calls** go through the generated client: change the api's route, run `bun run contract:gen`, then call it with `webApi(c)`.
- **Naming.** kebab-case files and folders, tests beside the file as `<name>.test.ts` (`<name>.db.test.ts` when it needs a database). `CONTRIBUTING.md` ("Naming").

## Testing

- `bun run test apps/web/src/<file>.test.ts`: unit tests run against `FakeApi` (`src/test-support/fake-api.ts`, installed by the preload), which answers `/api/v1/me` and whatever paths a test declares; an unanswered path is a 501 that names it.
- `bun run test apps/web/tests/db/<file>.db.test.ts`: a throwaway Postgres plus the real api (`startRealApi`, through uv); needs `initdb` and uv, else skipped.
- `CHROME_BIN=/usr/bin/chromium bun run check:nav` for pages, nav and Turbo; `bun run preview:app --shots` for the look; `bun run parity:pages` for the page goldens. The `foodable-test` skill has each recipe and the isolated stack.
