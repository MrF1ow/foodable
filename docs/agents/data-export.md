# Data export

Read this before touching `export_all_data`, the export section of `apps/api/foodable_api/domains/nutrition/service.py` (the CSV builders, `build_zip`, `load_rows`, the link signing), `POST /api/v1/nutrition/exports`, `GET /exports/{token}`, `export_archives` or the export sweep.

**One archive, two doors.** The MCP tool `export_all_data` and the web's Settings › Export (which calls `POST /api/v1/nutrition/exports`, the tool's REST twin, for the signed-in person) build the same ZIP: `meals.csv`, `meal_items.csv`, `water.csv`, `weight.csv`, `goals.csv`, `goal_days.csv`, `profile.csv` and a `README.txt`. It is upserted into `public.export_archives` (one row per user, so each export overwrites the last), and the answer is a 60-minute link to `GET /exports/{token}`, which the api serves (Caddy routes `/exports/*` to it; without Caddy the web hands the request to the api).

- The token is an `e1.` HMAC over the user id and expiry (seconds), keyed from the session secret (`SESSION_SECRET`; outside production, a 32+ character `OAUTH_CLIENT_SECRET` when it is unset). It is not a session cookie, and the access logs redact it.
- The route verifies it and streams `application/zip` with `Cache-Control: no-store`. Invalid, expired and missing archives all get the same 404. The REST door spends the person's `user:<id>` rate-limit bucket; over it is a 429 and nothing is built.
- A meals-only `export_meals` was removed rather than kept: two overlapping export tools made "export my data" ambiguous for the model, and the meal history is `meals.csv` inside the archive.
- The `export-sweep` job (`domains/nutrition/jobs.py`, every 10 minutes) deletes rows whose `expires_at` is in the past, so nothing outlives its link by more than one sweep. Account deletion drops the row through the `public.users` cascade.
- The household token may export a member's data; the archive row still belongs to that member and is written as the system, for a member of the token's household only.

## The ZIP writer

`build_zip` is a hand-rolled store-only (method 0) ZIP writer: seven small CSVs do not justify a dependency, and the archive must be byte for byte what the TS server built from the same rows at the same instant. Two things in it are load-bearing:

- Every size and offset is a **UTF-8 byte** length. A multi-byte character in a meal description otherwise desyncs every following offset.
- The DOS date/time is read in **UTC**, or the same instant emits different bytes on different machines and the determinism the tests rest on evaporates.

## Invariants

- **Every CSV pairs each timestamp with a `timezone` column** naming the zone it is rendered in, exactly as the meal export always has. An offset-less wall clock with nothing beside it silently re-resolves against whatever timezone the account has later; that was #97.
- **Every builder emits its header even with zero rows**, and `goals.csv` / `profile.csv` are header-only when the record is null. A file that vanishes when a table is empty makes the archive shape unpredictable for anything reading it.
- **`meals.csv` is exactly `build_meals_csv`**, whose headers are the importer's column aliases. It is the only file with a way back in (see `docs/agents/meal-import.md`); renaming a column there for looks breaks a re-import silently. `meals.servings` (the multiplier a quick meal was saved at) is deliberately not a column: the CSV contract stays as it is, so a re-imported meal reads as 1 serving, and its totals, which already include the multiplier, are unchanged.
- **Alcohol is not gated on `alcohol_tracking_enabled`.** The opt-in governs display, not the export: the archive is meant to be a complete copy of what was logged, and withholding rows the user later hid would break that.
- **`load_rows` reads everything in one transaction**, each domain's rows through that domain's service or repository, and the time zone and weight unit from the one profile row it reads. One snapshot means the files agree with each other; reading row by row in separate transactions would not.
- **Nothing caps the rows.** The Supabase-era client capped reads at 1000, which truncated an export once (#66); the api reads with plain SQL and no limit. Never add a `limit` or paging to an export read without making the whole archive page through it.
