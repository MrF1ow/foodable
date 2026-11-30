import { SQL, type SQL as SqlClient } from "bun";
import { setSqlForTests } from "../sql.js";

/** Well inside the 5 s test timeout, so a failure reads as this message. */
export async function waitForLockWaiters(
    sql: SqlClient,
    count: number,
): Promise<void> {
    const deadline = Date.now() + 2_000;
    while (Date.now() < deadline) {
        const [row] = await sql`
            select count(*)::int as n
            from pg_stat_activity
            where datname = current_database()
              and wait_event_type = 'Lock'
        `;
        if (row.n >= count) return;
        await Bun.sleep(10);
    }
    throw new Error(`expected ${count} sessions waiting on the row lock`);
}

/**
 * Opens a holder transaction that runs `hold` and then waits, starts `run` on
 * two writers that each get their own max-1 client, waits until both block on
 * the holder's lock, then ends the holder (`end`) so both can finish.
 *
 * The harness pools are max 1, so a plain `Promise.all` of two adapter calls
 * serialises on the one connection and cannot race; the writers need their own
 * clients. `run` must call the adapter on its first line, because the clients
 * are swapped in with `setSqlForTests` just before each call.
 */
async function raceBehindHolder<T>(opts: {
    url: string;
    restoreSql: SqlClient;
    hold: (tx: SqlClient) => Promise<void>;
    end: "rollback" | "commit";
    run: (client: SqlClient) => Promise<T>;
}): Promise<[T, T]> {
    const holder = new SQL(opts.url, { prepare: false, max: 1 });
    const left = new SQL(opts.url, { prepare: false, max: 1 });
    const right = new SQL(opts.url, { prepare: false, max: 1 });
    const observer = new SQL(opts.url, { prepare: false, max: 1 });
    let releaseLock!: () => void;
    const lockReleased = new Promise<void>((r) => (releaseLock = r));
    let lockTaken!: () => void;
    const lockHeld = new Promise<void>((r) => (lockTaken = r));
    const holding = holder.begin(async (tx) => {
        await opts.hold(tx);
        lockTaken();
        await lockReleased;
        if (opts.end === "rollback") {
            throw new Error("rollback holding transaction");
        }
    });
    try {
        await lockHeld;
        setSqlForTests(left);
        const first = opts.run(left);
        setSqlForTests(right);
        const second = opts.run(right);
        setSqlForTests(opts.restoreSql);
        await waitForLockWaiters(observer, 2);
        releaseLock();
        await Promise.allSettled([holding]);
        return await Promise.all([first, second]);
    } finally {
        releaseLock();
        setSqlForTests(opts.restoreSql);
        await Promise.allSettled([holding]);
        await Promise.all([
            holder.close(),
            left.close(),
            right.close(),
            observer.close(),
        ]);
    }
}

/**
 * Holds an uncommitted row on `blockInsert` so two concurrent writers block on
 * the same unique key, then rolls the holder back so both can race.
 */
export async function raceOnUniqueKey<T>(opts: {
    url: string;
    restoreSql: SqlClient;
    blockInsert: (tx: SqlClient) => Promise<void>;
    run: (client: SqlClient) => Promise<T>;
}): Promise<[T, T]> {
    return raceBehindHolder({
        url: opts.url,
        restoreSql: opts.restoreSql,
        hold: opts.blockInsert,
        end: "rollback",
        run: opts.run,
    });
}

/**
 * Locks one existing row (`lockRow`, a `select ... for update`) so two
 * concurrent writers of that row both queue behind it, then commits the holder
 * so they run one after the other. A writer that takes the same row lock
 * itself reads the other's committed change; one that does not reads before the
 * holder commits and overwrites it.
 */
export async function raceOnRowLock<T>(opts: {
    url: string;
    restoreSql: SqlClient;
    lockRow: (tx: SqlClient) => Promise<void>;
    run: (client: SqlClient) => Promise<T>;
}): Promise<[T, T]> {
    return raceBehindHolder({
        url: opts.url,
        restoreSql: opts.restoreSql,
        hold: opts.lockRow,
        end: "commit",
        run: opts.run,
    });
}
