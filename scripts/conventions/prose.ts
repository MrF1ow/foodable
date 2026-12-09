// The prose in a file: what a person wrote for other people to read, as
// opposed to what the program runs. In code that is its comments, its
// docstrings and its test names; in Markdown it is every line; in an OpenAPI
// document it is the descriptions. String
// literals and identifiers are code, so a list of seat labels in the code is
// not prose. plan-ids.test.ts reads this to keep plan references out of the repo.
import ts from "typescript";

/**
 * One line of prose, with the 1-based line it starts on in its file.
 * `identifier` marks a name read out of an identifier (a Python
 * `def test_…`), which has no capitals to tell an id from a word.
 */
export interface ProseLine {
    line: number;
    text: string;
    identifier?: true;
}

const SCRIPT = /\.(?:ts|tsx|mts|cts|js|mjs|cjs)$/;
const PYTHON = /\.py$/;
const HASH =
    /\.(?:toml|ya?ml|sh)$|(?:^|\/)(?:Dockerfile[^/]*|Caddyfile)$|(?:^|\/)\.env\.example$/;
const SQL = /\.sql$/;
const CSS = /\.css$/;
const MARKDOWN = /\.md$/;
/** A generated OpenAPI document, whose descriptions are the api's docstrings. */
const OPENAPI = /(?:^|\/)openapi\.json$/;

/** Whether `prose` knows how to read a file of this name. */
export function readsProseOf(path: string): boolean {
    return [SCRIPT, PYTHON, HASH, SQL, CSS, MARKDOWN, OPENAPI].some((re) =>
        re.test(path),
    );
}

/** The prose lines of a file, by its name's kind; nothing for other kinds. */
export function prose(path: string, text: string): ProseLine[] {
    if (MARKDOWN.test(path)) return split(text, 1);
    if (SCRIPT.test(path)) return scriptProse(path, text);
    if (PYTHON.test(path)) return pythonProse(text);
    if (SQL.test(path)) return sqlProse(text);
    if (CSS.test(path)) return blockComments(text);
    if (HASH.test(path)) return hashComments(text);
    if (OPENAPI.test(path))
        return split(text, 1).filter((l) => /^\s*"description":/.test(l.text));
    return [];
}

function split(text: string, firstLine: number): ProseLine[] {
    return text.split("\n").map((t, i) => ({ line: firstLine + i, text: t }));
}

function lineAt(text: string): (pos: number) => number {
    const starts = [0];
    for (let i = 0; i < text.length; i++)
        if (text[i] === "\n") starts.push(i + 1);
    return (pos) => {
        let lo = 0;
        let hi = starts.length - 1;
        while (lo < hi) {
            const mid = (lo + hi + 1) >> 1;
            if ((starts[mid] ?? 0) <= pos) lo = mid;
            else hi = mid - 1;
        }
        return lo + 1;
    };
}

/**
 * A function that names a test: test, it, describe, and a wrapper of theirs
 * such as describeDb. `items(…)` or `testing(…)` is not one.
 */
const TEST_FUNCTION =
    /^(?:test|it|describe)(?:[A-Z_$][\w$]*)?$|^[a-z][\w$]*(?:Test|Describe)$/;

/**
 * Whether a call names a test: its callee, through modifiers (`.skip`,
 * `.each(rows)`, `.skipIf(c)`, a tagged table), starts at a test function.
 * So `test.each(rows)("name")` and `describeDb("name")` both count.
 */
function namesATest(call: ts.CallExpression): boolean {
    let callee: ts.Expression = call.expression;
    for (;;) {
        if (
            ts.isPropertyAccessExpression(callee) ||
            ts.isElementAccessExpression(callee) ||
            ts.isCallExpression(callee) ||
            ts.isNonNullExpression(callee) ||
            ts.isParenthesizedExpression(callee)
        )
            callee = callee.expression;
        else if (ts.isTaggedTemplateExpression(callee)) callee = callee.tag;
        else if (ts.isConditionalExpression(callee))
            // `(enabled ? describe : describe.skip)("name")`: either branch.
            callee = callee.whenTrue;
        else break;
    }
    return ts.isIdentifier(callee) && TEST_FUNCTION.test(callee.text);
}

/** Tokens after which a `/` divides rather than starts a regex. */
const ENDS_EXPRESSION = new Set<ts.SyntaxKind>([
    ts.SyntaxKind.Identifier,
    ts.SyntaxKind.PrivateIdentifier,
    ts.SyntaxKind.NumericLiteral,
    ts.SyntaxKind.BigIntLiteral,
    ts.SyntaxKind.StringLiteral,
    ts.SyntaxKind.NoSubstitutionTemplateLiteral,
    ts.SyntaxKind.TemplateTail,
    ts.SyntaxKind.RegularExpressionLiteral,
    ts.SyntaxKind.CloseParenToken,
    ts.SyntaxKind.CloseBracketToken,
    ts.SyntaxKind.CloseBraceToken,
    ts.SyntaxKind.PlusPlusToken,
    ts.SyntaxKind.MinusMinusToken,
    ts.SyntaxKind.ThisKeyword,
    ts.SyntaxKind.SuperKeyword,
    ts.SyntaxKind.TrueKeyword,
    ts.SyntaxKind.FalseKeyword,
    ts.SyntaxKind.NullKeyword,
]);

function scriptProse(path: string, text: string): ProseLine[] {
    const at = lineAt(text);
    const out: ProseLine[] = [];
    const add = (pos: number, chunk: string) =>
        out.push(...split(chunk, at(pos)));

    // Comments, from the scanner: it sees every comment, wherever it sits.
    const variant = path.endsWith("x")
        ? ts.LanguageVariant.JSX
        : ts.LanguageVariant.Standard;
    const scanner = ts.createScanner(
        ts.ScriptTarget.Latest,
        false,
        variant,
        text,
    );
    const braces: boolean[] = []; // true where a `}` ends a template's ${…}
    let previous = ts.SyntaxKind.Unknown;
    for (
        let kind = scanner.scan();
        kind !== ts.SyntaxKind.EndOfFileToken;
        kind = scanner.scan()
    ) {
        switch (kind) {
            case ts.SyntaxKind.SingleLineCommentTrivia:
            case ts.SyntaxKind.MultiLineCommentTrivia:
                add(scanner.getTokenStart(), scanner.getTokenText());
                continue;
            case ts.SyntaxKind.WhitespaceTrivia:
            case ts.SyntaxKind.NewLineTrivia:
            case ts.SyntaxKind.ShebangTrivia:
            case ts.SyntaxKind.ConflictMarkerTrivia:
                continue;
            case ts.SyntaxKind.OpenBraceToken:
                braces.push(false);
                break;
            case ts.SyntaxKind.TemplateHead:
                braces.push(true);
                break;
            case ts.SyntaxKind.CloseBraceToken:
                if (braces.pop()) {
                    kind = scanner.reScanTemplateToken(false);
                    if (kind === ts.SyntaxKind.TemplateMiddle)
                        braces.push(true);
                }
                break;
            case ts.SyntaxKind.SlashToken:
            case ts.SyntaxKind.SlashEqualsToken:
                if (!ENDS_EXPRESSION.has(previous))
                    kind = scanner.reScanSlashToken();
                break;
        }
        previous = kind;
    }

    // Test names, from the syntax tree: the first argument of test(…) and kin.
    // In `test.each(rows)("name")` the inner call's first argument is the
    // rows, which are not a string, so only the name is read.
    const kind = path.endsWith("x") ? ts.ScriptKind.TSX : ts.ScriptKind.TS;
    const file = ts.createSourceFile(
        path,
        text,
        ts.ScriptTarget.Latest,
        true,
        kind,
    );
    const visit = (node: ts.Node): void => {
        if (ts.isCallExpression(node) && namesATest(node)) {
            // The name is the first string argument: `describeDb(enabled,
            // "name", fn)` puts a flag before it. A computed name ("a " + x,
            // a const, an alias such as `const t = test`) is not read.
            const name = node.arguments.find(
                (a) =>
                    ts.isStringLiteral(a) ||
                    ts.isNoSubstitutionTemplateLiteral(a) ||
                    ts.isTemplateExpression(a),
            );
            if (
                name &&
                (ts.isStringLiteral(name) ||
                    ts.isNoSubstitutionTemplateLiteral(name) ||
                    ts.isTemplateExpression(name))
            )
                add(name.getStart(file), name.getText(file));
        }
        ts.forEachChild(node, visit);
    };
    visit(file);
    return out.sort((a, b) => a.line - b.line);
}

/**
 * Python's comments, its docstrings (a string that starts a statement) and
 * its test names (`def test_…`, read with spaces for the underscores).
 */
function pythonProse(text: string): ProseLine[] {
    const out: ProseLine[] = [];
    const n = text.length;
    let i = 0;
    let line = 1;
    let depth = 0; // open brackets: a string inside them is an argument
    let statementStart = true;
    let afterDef = false;
    while (i < n) {
        const c = text[i] ?? "";
        if (c === "\n") {
            line++;
            i++;
            if (depth === 0) statementStart = true;
            continue;
        }
        if (c === "\\" && text[i + 1] === "\n") {
            line++;
            i += 2;
            continue;
        }
        if (/[ \t\r\f]/.test(c)) {
            i++;
            continue;
        }
        if (c === "#") {
            const end = text.indexOf("\n", i);
            const stop = end < 0 ? n : end;
            out.push({ line, text: text.slice(i, stop) });
            i = stop;
            continue;
        }
        const quote = /^[rRbBuUfF]{0,2}('''|"""|'|")/.exec(
            text.slice(i, i + 5),
        );
        if (quote) {
            const q = quote[1] ?? '"';
            const start = i;
            const startLine = line;
            i += quote[0].length;
            while (i < n && !text.startsWith(q, i)) {
                if (text[i] === "\\") i++;
                else if (text[i] === "\n" && q.length === 1) break;
                if (text[i] === "\n") line++;
                i++;
            }
            i += q.length;
            if (statementStart && depth === 0)
                out.push(
                    ...split(text.slice(start, Math.min(i, n)), startLine),
                );
            statementStart = false;
            afterDef = false;
            continue;
        }
        const word = /^[A-Za-z_]\w*/.exec(text.slice(i, i + 200));
        if (word) {
            if (afterDef && word[0].startsWith("test"))
                out.push({
                    line,
                    text: word[0].replace(/_/g, " "),
                    identifier: true,
                });
            afterDef = word[0] === "def";
            statementStart = false;
            i += word[0].length;
            continue;
        }
        if ("([{".includes(c)) depth++;
        else if (")]}".includes(c)) depth = Math.max(0, depth - 1);
        statementStart = false;
        afterDef = false;
        i++;
    }
    return out;
}

/** `#` comments: at a line's start or after a space, outside quotes. */
function hashComments(text: string): ProseLine[] {
    const out: ProseLine[] = [];
    text.split("\n").forEach((source, index) => {
        let quote = "";
        for (let i = 0; i < source.length; i++) {
            const c = source[i];
            if (quote) {
                if (c === "\\") i++;
                else if (c === quote) quote = "";
            } else if (c === '"' || c === "'") quote = c;
            else if (c === "#" && (i === 0 || /\s/.test(source[i - 1] ?? ""))) {
                out.push({ line: index + 1, text: source.slice(i) });
                return;
            }
        }
    });
    return out;
}

/** `/* … *\/` comments, across lines. */
function blockComments(text: string): ProseLine[] {
    const at = lineAt(text);
    const out: ProseLine[] = [];
    for (const m of text.matchAll(/\/\*[\s\S]*?(?:\*\/|$)/g))
        out.push(...split(m[0], at(m.index)));
    return out;
}

/** SQL's `--` and `/* … *\/` comments, outside quoted text. */
function sqlProse(text: string): ProseLine[] {
    const at = lineAt(text);
    const out: ProseLine[] = [];
    const n = text.length;
    let i = 0;
    while (i < n) {
        const c = text[i];
        if (c === "'" || c === '"') {
            i++;
            while (i < n && text[i] !== c) i++;
            i++;
        } else if (text.startsWith("--", i)) {
            const end = text.indexOf("\n", i);
            const stop = end < 0 ? n : end;
            out.push({ line: at(i), text: text.slice(i, stop) });
            i = stop;
        } else if (text.startsWith("/*", i)) {
            const end = text.indexOf("*/", i + 2);
            const stop = end < 0 ? n : end + 2;
            out.push(...split(text.slice(i, stop), at(i)));
            i = stop;
        } else i++;
    }
    return out;
}
