/**
 * Persistent local Postgres for development (no Docker).
 *
 *   bun run db:dev init | start | stop | status | url | migrate
 *
 * `init` and `migrate` run the Python migration runner (apps/api) against this
 * database, so they need uv; nothing here reads DATABASE_URL.
 *
 * Data: FOODABLE_PG_DIR (default ~/.local/share/foodable/pg)
 * Port: FOODABLE_PG_PORT (default 54330; avoids Supabase 54321–54324; dry-run uses a free port unless PG_DRYRUN_PORT is set)
 */

import { parseDevDbCommand } from "../../../scripts/lib/pg/dev-db-config.js";
import { openPersistentPostgres } from "../../../scripts/lib/pg/pg-persistent.js";
import { runPythonMigrate } from "../../../scripts/lib/pg/python-migrate.js";

const cmd = parseDevDbCommand(process.argv);
const pg = await openPersistentPostgres();

async function runMigrate(): Promise<void> {
    const { code } = await runPythonMigrate(pg.url, [], { inherit: true });
    if (code !== 0) process.exit(code);
}

switch (cmd) {
    case "init": {
        const initialized = await pg.isInitialized();
        if (!initialized) {
            await pg.initCluster();
            console.log(`Initialized Postgres in ${pg.dataDir}`);
        } else {
            console.log(`Already initialized: ${pg.dataDir}`);
        }
        await pg.start();
        await pg.ensureDatabase();
        await runMigrate();
        console.log(pg.url);
        break;
    }
    case "start":
        await pg.start();
        console.log(`Postgres running on 127.0.0.1:${pg.port}`);
        break;
    case "stop":
        await pg.stop();
        console.log("Postgres stopped");
        break;
    case "status": {
        const initialized = await pg.isInitialized();
        if (!initialized) {
            console.log("not initialized");
            process.exitCode = 1;
            break;
        }
        const running = await pg.isRunning();
        console.log(running ? "running" : "stopped");
        if (!running) process.exitCode = 1;
        break;
    }
    case "url":
        console.log(pg.url);
        break;
    case "migrate":
        if (!(await pg.isRunning())) {
            console.error("Postgres is not running. Run: bun run db:dev start");
            process.exit(1);
        }
        await runMigrate();
        break;
}
