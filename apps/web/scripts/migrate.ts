// Retired for everything but one caller: the pre-deploy of the service built from
// the root Dockerfile (`preDeploy: "bun run db:migrate"` in .railway/railway.ts,
// run from /app/apps/web), which is Bun only and has no uv or Python. It lives
// until that service and its Dockerfile go (P19). Everyone else, the root
// `bun run db:migrate`, `db:dev migrate`, `db:dryrun`, compose and the api image,
// runs the Python runner (apps/api, `python -m foodable_api.migrate`), which writes
// the same ledger: scripts/lib/pg/migrate-python.test.ts holds the two to it, and
// scripts/lib/pg/migrate.test.ts tests this runner itself.
import { SQL } from "bun";
import { migrate } from "../../../scripts/lib/pg/migrate.js";

const url = process.env.DATABASE_URL;
if (!url) {
    console.error("DATABASE_URL is not set");
    process.exit(1);
}

const sql = new SQL(url, { prepare: false, max: 1 });

if (process.argv.includes("--list")) {
    const { applied, pending } = await migrate(sql, { dryRun: true });
    for (const line of applied) console.log(`applied  ${line}`);
    for (const line of pending) console.log(`pending  ${line}`);
    await sql.close();
    process.exit(0);
}

const log = (line: string) => console.log(line);
await migrate(sql, { log });
await sql.close();
