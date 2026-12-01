export type MigrationStatus = "added" | "modified" | "deleted" | "renamed";

export type MigrationChange = {
    status: MigrationStatus;
    path: string;
    previousPath?: string;
    /** git's rename similarity, 0-100; 100 means the contents are identical. */
    similarity?: number;
    contents?: string;
};

export type Finding = {
    rule:
        | "immutable"
        | "name"
        | "timestamp"
        | "duplicate"
        | "contract"
        | "rls"
        | "contents";
    path: string;
    message: string;
};

export const MIGRATIONS_DIR = "db/migrations";
// Where migrations lived before the move to db/migrations. Still diffed, so a
// stray file there fails the name rule instead of slipping past CI.
export const LEGACY_MIGRATIONS_DIR = "supabase/migrations";

const MIGRATION_NAME_RE = /^db\/migrations\/(\d{14})_([a-z0-9_]+)\.sql$/;

// A new migration says what it does in its name: <verb>_<object> (I19). Files
// already on main keep their names; the checker only ever reads new ones.
export const MIGRATION_VERBS = [
    "create",
    "add",
    "backfill",
    "drop",
    "alter",
    "rename",
] as const;
const VERB_OBJECT_RE = new RegExp(
    `^(?:${MIGRATION_VERBS.join("|")})_[a-z0-9]+(?:_[a-z0-9]+)*$`,
);

const CONTRACT_MARKER_RE = /^--[ \t]*foodable:contract[ \t]+\S/m;

export function stripSql(sql: string): string {
    let result = "";
    let i = 0;
    const n = sql.length;

    while (i < n) {
        if (sql[i] === "$") {
            const rest = sql.slice(i);
            const open = rest.match(/^(\$[A-Za-z_0-9]*\$)/);
            if (open) {
                const tag = open[1]!;
                const closeAt = sql.indexOf(tag, i + tag.length);
                if (closeAt === -1) {
                    i = n;
                    result += " ";
                    continue;
                }
                i = closeAt + tag.length;
                result += " ";
                continue;
            }
        }

        if (sql[i] === "/" && sql[i + 1] === "*") {
            const end = sql.indexOf("*/", i + 2);
            i = end === -1 ? n : end + 2;
            result += " ";
            continue;
        }

        if (sql[i] === "-" && sql[i + 1] === "-") {
            while (i < n && sql[i] !== "\n") i++;
            if (i < n) {
                result += "\n";
                i++;
            }
            continue;
        }

        if (sql[i] === "'") {
            i++;
            while (i < n) {
                if (sql[i] === "'") {
                    if (sql[i + 1] === "'") {
                        i += 2;
                        continue;
                    }
                    i++;
                    break;
                }
                i++;
            }
            result += " ";
            continue;
        }

        result += sql[i];
        i++;
    }

    return result;
}

function unquoteIdent(name: string): string {
    const t = name.trim();
    if (t.startsWith('"') && t.endsWith('"') && t.length >= 2) {
        return t.slice(1, -1);
    }
    return t;
}

function tableKey(schema: string | undefined, table: string): string {
    const s = schema ? unquoteIdent(schema).toLowerCase() : "public";
    return `${s}.${unquoteIdent(table).toLowerCase()}`;
}

function findCreatedTables(stripped: string): string[] {
    const re =
        /create\s+table\s+(?:if\s+not\s+exists\s+)?(?:(?:"[^"]+"|[a-zA-Z_][\w]*)\.)?(?:"[^"]+"|[a-zA-Z_][\w]*)/gi;
    const keys: string[] = [];
    let m: RegExpExecArray | null;
    while ((m = re.exec(stripped)) !== null) {
        const fragment = m[0]!;
        const nameRe =
            /create\s+table\s+(?:if\s+not\s+exists\s+)?(?:(?:"[^"]+"|[a-zA-Z_][\w]*)\.)?(?:"[^"]+"|[a-zA-Z_][\w]*)/i;
        const nm = fragment.match(nameRe);
        if (!nm) continue;
        const full = nm[0]!.replace(
            /^create\s+table\s+(?:if\s+not\s+exists\s+)?/i,
            "",
        );
        const parts = full.split(".");
        if (parts.length === 2) {
            keys.push(tableKey(parts[0], parts[1]!));
        } else {
            keys.push(tableKey(undefined, parts[0]!));
        }
    }
    return keys;
}

function tablesWithRls(stripped: string): Set<string> {
    const enabled = new Set<string>();
    const re =
        /alter\s+table\s+(?:only\s+)?(?:(?:"[^"]+"|[a-zA-Z_][\w]*)\.)?(?:"[^"]+"|[a-zA-Z_][\w]*)\s+enable\s+row\s+level\s+security/gi;
    let m: RegExpExecArray | null;
    while ((m = re.exec(stripped)) !== null) {
        const fragment = m[0]!;
        const nameRe =
            /alter\s+table\s+(?:only\s+)?(?:(?:"[^"]+"|[a-zA-Z_][\w]*)\.)?(?:"[^"]+"|[a-zA-Z_][\w]*)/i;
        const nm = fragment.match(nameRe);
        if (!nm) continue;
        const full = nm[0]!
            .replace(/^alter\s+table\s+(?:only\s+)?/i, "")
            .trim();
        const parts = full.split(".");
        if (parts.length === 2) {
            enabled.add(tableKey(parts[0], parts[1]!));
        } else {
            enabled.add(tableKey(undefined, parts[0]!));
        }
    }
    return enabled;
}

function deleteOrUpdateWithoutWhere(stmt: string): boolean {
    const s = stmt.replace(/\bon\s+delete\s+cascade\b/gi, " ");
    const trimmed = s.trim();
    if (!/^(with\b[\s\S]*?\s+)?(delete|update)\b/i.test(trimmed)) {
        return false;
    }
    return !/\bwhere\b/i.test(trimmed);
}

function statementNeedsContract(stmt: string): boolean {
    const s = stmt.trim();
    if (!s) return false;

    if (/^\s*drop\s+(function|policy|trigger|index|constraint)\b/i.test(s)) {
        return false;
    }
    if (/^\s*drop\s+table\b/i.test(s)) return true;
    if (/\bdrop\s+column\b/i.test(s)) return true;
    if (/^\s*truncate\b/i.test(s)) return true;
    if (/\brename\b/i.test(s)) return true;
    if (/\bset\s+not\s+null\b/i.test(s)) return true;
    if (/\balter\s+column\b[\s\S]*\btype\b/i.test(s)) return true;
    if (deleteOrUpdateWithoutWhere(s)) return true;

    return false;
}

function hasContractMarker(raw: string): boolean {
    return CONTRACT_MARKER_RE.test(raw);
}

function checkContract(path: string, contents: string): Finding | undefined {
    const stripped = stripSql(contents);
    const stmts = stripped.split(";").map((s) => s.trim());
    const needs = stmts.some(statementNeedsContract);
    if (!needs) return undefined;
    if (hasContractMarker(contents)) return undefined;
    return {
        rule: "contract",
        path,
        message:
            "destructive SQL requires a line matching -- foodable:contract <reason> with a non-empty reason",
    };
}

function checkRls(path: string, contents: string): Finding[] {
    const stripped = stripSql(contents);
    const created = findCreatedTables(stripped);
    const enabled = tablesWithRls(stripped);
    const findings: Finding[] = [];
    for (const table of created) {
        if (!enabled.has(table)) {
            const short = table.includes(".") ? table.split(".")[1]! : table;
            findings.push({
                rule: "rls",
                path,
                message: `CREATE TABLE must include ALTER TABLE ... ENABLE ROW LEVEL SECURITY for ${short}`,
            });
        }
    }
    return findings;
}

/**
 * The one rename CI allows: an applied migration moved unchanged from the
 * legacy folder to db/migrations under the same file name. The runner keys
 * history by version, so the database cannot tell the difference.
 */
export function isRelocation(change: MigrationChange): boolean {
    if (change.status !== "renamed" || change.similarity !== 100) return false;
    const prev = change.previousPath ?? "";
    const prefix = `${LEGACY_MIGRATIONS_DIR}/`;
    if (!prev.startsWith(prefix)) return false;
    return change.path === `${MIGRATIONS_DIR}/${prev.slice(prefix.length)}`;
}

function immutableMessage(path: string): string {
    return `immutable: ${path} exists on the base branch and cannot be edited, renamed, or deleted.`;
}

/** One message for every name the rule refuses: the shape, with the verb in it. */
const nameMessage = `migration filename must be db/migrations/<14-digit timestamp>_<verb>_<object>.sql (snake_case), with the verb one of ${MIGRATION_VERBS.join(", ")}`;

function checkNewFile(
    path: string,
    contents: string | undefined,
    newestBaseTimestamp: string | null,
): Finding[] {
    const findings: Finding[] = [];
    const nameMatch = MIGRATION_NAME_RE.exec(path);
    if (!nameMatch) {
        findings.push({
            rule: "name",
            path,
            message: nameMessage,
        });
        return findings;
    }

    if (!VERB_OBJECT_RE.test(nameMatch[2]!)) {
        findings.push({
            rule: "name",
            path,
            message: nameMessage,
        });
    }

    const timestamp = nameMatch[1]!;
    if (newestBaseTimestamp !== null && timestamp <= newestBaseTimestamp) {
        findings.push({
            rule: "timestamp",
            path,
            message: `migration timestamp ${timestamp} must be later than ${newestBaseTimestamp}; rebase and renumber`,
        });
    }

    if (contents === undefined) {
        findings.push({
            rule: "contents",
            path,
            message:
                "migration file contents are required for added or renamed migrations",
        });
        return findings;
    }

    const contract = checkContract(path, contents);
    if (contract) findings.push(contract);
    findings.push(...checkRls(path, contents));
    return findings;
}

/**
 * Two new files with one 14-digit version. The ledger is keyed by version, so
 * the runner would apply one file's SQL under the other's row. A new file that
 * shares its version with one already on main is the timestamp rule's: it is
 * never later than the newest base version.
 */
function checkDuplicateVersions(paths: string[]): Finding[] {
    const firstByVersion = new Map<string, string>();
    const findings: Finding[] = [];
    for (const path of paths) {
        const version = MIGRATION_NAME_RE.exec(path)?.[1];
        if (version === undefined) continue;
        const first = firstByVersion.get(version);
        if (first === undefined) {
            firstByVersion.set(version, path);
            continue;
        }
        findings.push({
            rule: "duplicate",
            path,
            message: `migration version ${version} is already used by ${first}; give each new migration its own timestamp`,
        });
    }
    return findings;
}

export function checkMigrations(opts: {
    changes: MigrationChange[];
    newestBaseTimestamp: string | null;
}): Finding[] {
    const { changes, newestBaseTimestamp } = opts;
    const findings: Finding[] = [];

    findings.push(
        ...checkDuplicateVersions(
            changes
                .filter(
                    (c) =>
                        (c.status === "added" || c.status === "renamed") &&
                        !isRelocation(c),
                )
                .map((c) => c.path)
                .sort(),
        ),
    );

    for (const change of changes) {
        if (change.status === "modified" || change.status === "deleted") {
            findings.push({
                rule: "immutable",
                path: change.path,
                message: immutableMessage(change.path),
            });
            continue;
        }

        if (isRelocation(change)) continue;

        if (change.status === "renamed") {
            const prev = change.previousPath ?? change.path;
            findings.push({
                rule: "immutable",
                path: prev,
                message: immutableMessage(prev),
            });
            findings.push(
                ...checkNewFile(
                    change.path,
                    change.contents,
                    newestBaseTimestamp,
                ),
            );
            continue;
        }

        if (change.status === "added") {
            findings.push(
                ...checkNewFile(
                    change.path,
                    change.contents,
                    newestBaseTimestamp,
                ),
            );
        }
    }

    return findings;
}
