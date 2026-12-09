"""Reading SQL the way the server will: the statement splitter and the transaction guard.

A port of ``splitSqlStatements`` and ``findTransactionControlStatement`` from the Bun
runner (``apps/server/src/db/migrate.ts``), kept behaviour for behaviour: the guard
must refuse exactly what the old runner refused, no more and no fewer.
"""

# What JavaScript's ``\s`` and ``String.prototype.trim`` treat as white space. Python's
# own ``str.strip`` differs at the edges (it keeps U+FEFF, it strips U+001C to U+001F),
# and the guard is a refusal, so it follows the runner it replaces.
_JS_SPACE = "".join(
    chr(code)
    for code in (
        # Tab, line feed, vertical tab, form feed, carriage return, space, no-break space.
        *(9, 10, 11, 12, 13, 32, 0xA0),
        # Ogham space mark, the en and em spaces through the hair space (U+2000-200A).
        0x1680,
        *range(0x2000, 0x200B),
        # Line and paragraph separators, narrow no-break, medium mathematical and
        # ideographic spaces, and the byte order mark.
        *(0x2028, 0x2029, 0x202F, 0x205F, 0x3000, 0xFEFF),
    )
)

# Leading keywords of a top-level statement that starts, ends or hands off a
# transaction. Inside a migration any of them would commit or abort the runner's own
# per-file transaction early. PL/pgSQL begin/end only ever appear inside dollar-quoted
# bodies, which ``split_sql_statements`` keeps whole.
_TX_CONTROL_FIRST_WORDS = frozenset(
    {"begin", "start", "commit", "end", "rollback", "abort"}
)

_NAME_CHARS = frozenset(
    "ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_"
)
_DIGITS = frozenset("0123456789")


def _before(text: str, i: int) -> str:
    """The character before ``i``, or "" at the start (never Python's ``text[-1]``)."""
    return text[i - 1] if i > 0 else ""


def split_sql_statements(sql_text: str) -> list[str]:
    """Split SQL into top-level statements.

    Skips quoted strings (``'...'``, ``E'...'``), quoted identifiers (``"..."``),
    comments (``--`` and nested ``/* */``) and dollar-quoted bodies (``$$...$$``,
    ``$tag$...$tag$``). A single linear pass with no backtracking, so a hostile file
    cannot stall it.
    """
    statements: list[str] = []
    current: list[str] = []
    i = 0
    n = len(sql_text)

    def flush() -> None:
        text = "".join(current).strip(_JS_SPACE)
        if text:
            statements.append(text)
        current.clear()

    while i < n:
        c = sql_text[i]
        nxt = sql_text[i + 1] if i + 1 < n else ""
        if c == "-" and nxt == "-":
            while i < n and sql_text[i] != "\n":
                i += 1
            current.append(" ")
            continue
        if c == "/" and nxt == "*":
            depth = 1
            i += 2
            while i < n and depth > 0:
                if sql_text[i] == "/" and sql_text[i + 1 : i + 2] == "*":
                    depth += 1
                    i += 2
                elif sql_text[i] == "*" and sql_text[i + 1 : i + 2] == "/":
                    depth -= 1
                    i += 2
                else:
                    i += 1
            current.append(" ")
            continue
        if c == "'":
            escapes = _before(sql_text, i) in ("e", "E")
            current.append(c)
            i += 1
            while i < n:
                d = sql_text[i]
                current.append(d)
                i += 1
                if escapes and d == "\\":
                    if i < n:
                        current.append(sql_text[i])
                        i += 1
                elif d == "'":
                    if sql_text[i : i + 1] == "'":
                        current.append("'")
                        i += 1
                    else:
                        break
            continue
        if c == '"':
            current.append(c)
            i += 1
            while i < n:
                d = sql_text[i]
                current.append(d)
                i += 1
                if d == '"':
                    if sql_text[i : i + 1] == '"':
                        current.append('"')
                        i += 1
                    else:
                        break
            continue
        if c == "$" and _before(sql_text, i) not in _NAME_CHARS:
            j = i + 1
            while j < n and sql_text[j] in _NAME_CHARS:
                j += 1
            tag = sql_text[i : j + 1]
            # A tag is ``$name$``; ``$1`` (a positional parameter) is not one.
            if sql_text[j : j + 1] == "$" and not (len(tag) > 1 and tag[1] in _DIGITS):
                close_at = sql_text.find(tag, j + 1)
                end = n if close_at == -1 else close_at + len(tag)
                current.append(sql_text[i:end])
                i = end
                continue
        if c == ";":
            flush()
            i += 1
            continue
        current.append(c)
        i += 1
    flush()
    return statements


def find_transaction_control_statement(sql_text: str) -> str | None:
    """The first top-level statement that begins, ends or hands off a transaction."""
    for statement in split_sql_statements(sql_text):
        words = _first_two_words(statement.lower())
        first = words[0] if words else ""
        second = words[1] if len(words) > 1 else ""
        if first in _TX_CONTROL_FIRST_WORDS:
            return statement
        if first == "prepare" and second == "transaction":
            return statement
    return None


def _first_two_words(text: str) -> list[str]:
    """``text.split(/\\s+/, 2)`` in JavaScript: at most two pieces, the rest dropped."""
    words: list[str] = []
    i = 0
    n = len(text)
    while len(words) < 2:
        start = i
        while i < n and text[i] not in _JS_SPACE:
            i += 1
        words.append(text[start:i])
        if i >= n:
            break
        while i < n and text[i] in _JS_SPACE:
            i += 1
    return words
