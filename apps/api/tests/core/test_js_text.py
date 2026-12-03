"""``js_text``: an /mcp body read as the TS transport reads it, checked against Bun.

The TS transport decodes the body with ``new TextDecoder()`` (the SDK's
``readRequestBody``) and parses it with ``JSON.parse``, which keeps a lone surrogate;
``JSON.stringify`` writes one back as its escape.
"""

import ast
import json
import random
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pydantic_core

from foodable_api.core.js_text import (
    SurrogateMarks,
    json_stringify,
    text_decoder_decode,
)
from tests.support.bun_eval import bun_eval

# Raw bytes a client can send (council r2, C104), then a seeded corpus of byte strings
# heavy in the bytes UTF-8 decoders disagree on.
_BYTES = [
    b'{"x":"a\xffb"}',
    b'{"x":"\xed\xa0\x80"}',
    b"\xef\xbb\xbf{}",
    b"\xef\xbb\xbf\xef\xbb\xbf{}",
    b"\xef\xbb",
    b"\xf4\x90\x80\x80",
    b"\xf0\x9f\x8d",
    b"\xe0\x80\xaf",
    b"\xc0\xaf",
    b"\xc2",
    b"",
]
_PALETTE = [
    *range(0x00, 0x80, 17),
    *range(0x80, 0x100),
    0xC2,
    0xDF,
    0xE0,
    0xED,
    0xEF,
    0xF0,
    0xF4,
    0xBB,
    0xBF,
]


def _corpus() -> list[bytes]:
    rng = random.Random(20261202)  # noqa: S311 - a repeatable corpus, not a secret
    return [
        bytes(rng.choice(_PALETTE) for _ in range(rng.randint(1, 12)))
        for _ in range(4000)
    ]


def test_a_body_decodes_as_the_ts_transport_decodes_it() -> None:
    bodies = [*_BYTES, *_corpus()]
    got = bun_eval(
        """const { readRequestBody } = await import("@modelcontextprotocol/server");
        const out = [];
        for (const hex of input) {
            const body = Buffer.from(hex, "hex");
            const read = await readRequestBody(
                new Request("http://api.test/mcp", { method: "POST", body }),
            );
            out.push(read.text);
        }
        return out;""",
        [body.hex() for body in bodies],
    )
    mine = [text_decoder_decode(body) for body in bodies]
    assert mine == got
    # Every ill-formed sequence is one U+FFFD per WHATWG maximal subpart: the same
    # count as TextDecoder, whatever the input.
    assert [t.count("\ufffd") for t in mine] == [t.count("\ufffd") for t in got]


BODIES = [
    r'{"notes":"a\ud800b"}',
    r'{"notes":"\udc00"}',
    r'{"notes":"\ud83c\udf55 pizza"}',
    r'{"notes":"\ud83c\ud83c\udf55"}',
    r'{"notes":"\udf55\ud83c"}',
    r'{"notes":"\\ud800"}',
    r'{"notes":"\\\ud800"}',
    r'{"notes":"\u0041\u00e9\uD800x\uDBFF\uDFFF"}',
    r'{"a\ud800":["\ud800",{"k":"\udfff"}]}',
    r'{"notes":"tail\ud800"}',
    r'{"notes":"\ud800\u0041"}',
    r'{"plain":"no escapes","n":1e3}',
]


def test_a_lone_surrogate_reaches_the_tool_as_json_parse_keeps_it() -> None:
    # Through a parser that refuses the escape (the 2025 transport's pydantic one).
    got = bun_eval("return input.map((body) => JSON.parse(body));", BODIES)
    mine: list[object] = []
    for body in BODIES:
        marks = SurrogateMarks()
        mine.append(marks.restore(pydantic_core.from_json(marks.carry(body))))
    assert mine == got


VALUES: list[object] = [
    "Invalid timezone: Mars\ud800.",
    {"a\udfff": ["\ud800", "\U0001f355", "\udf55\ud83c", "\\ud800"]},
    ["Pea\ufffd", "x\x00\x1f\x7f\u2028", 1.5],
]


def test_a_lone_surrogate_is_sent_as_json_stringify_writes_it() -> None:
    got = bun_eval("return input.map((value) => JSON.stringify(value));", VALUES)
    marks = SurrogateMarks()
    mine = [marks.wire(pydantic_core.to_json(marks.hide(v))) for v in VALUES]
    # The same JSON text, so the same value; a lone surrogate is its escape.
    assert [json.loads(m) for m in mine] == [json.loads(g) for g in got]
    assert b"\\ud800" in mine[0]
    assert b"\\udfff" in mine[1]
    assert all(b"\xef\xb7\x90" not in m for m in mine)


def test_a_body_with_no_lone_surrogate_is_left_as_it_is() -> None:
    body = r'{"a":"\ud83c\udf55","b":"\\ud800","c":"\n\u00e9"}'
    assert SurrogateMarks().carry(body) == body


def test_a_mark_is_one_request_s_and_no_other() -> None:
    first, second = SurrogateMarks(), SurrogateMarks()
    carried = first.carry(r'"\ud800"')
    assert second.restore(json.loads(carried)) == json.loads(carried)
    assert first.restore(json.loads(carried)) == "\ud800"


def test_a_value_is_written_as_json_stringify_writes_it() -> None:
    values = [*VALUES, "2026-11-29T08:00\ud800", '\U0001f355\udc00\\"\n']
    got = bun_eval("return input.map((value) => JSON.stringify(value));", values)
    assert [json_stringify(v) for v in values] == got


def test_a_body_of_nothing_but_lone_surrogates_fits_the_transport_once_carried() -> (
    None
):
    # Council r3 (C106): the body limit counts raw bytes and the transport (4 MiB)
    # counts the carried ones, so a mark may be at most 4x a 6-byte escape.
    escapes = (1024 * 1024 - 64) // 6
    body = '{"x":"' + "\\ud800" * escapes + '"}'
    carried = SurrogateMarks().carry(body).encode()
    assert len(carried) <= 4 * 1024 * 1024


def test_a_deep_argument_with_no_lone_surrogate_is_not_walked() -> None:
    # Council r3 (C108): restore() recursed over every argument, so a deep one
    # failed with RecursionError before the tool could refuse it.
    marks = SurrogateMarks()
    body = '{"date":' + "[" * 5000 + "]" * 5000 + "}"
    assert marks.carry(body) == body
    deep: list[Any] = []
    for _ in range(5000):
        deep = [deep]
    assert marks.restore({"date": deep})["date"] is deep


def test_a_mark_in_a_repr_is_sent_as_the_lone_surrogate_s_escape() -> None:
    # Council r3 (C107): pydantic's envelope error echoes the input's repr, which
    # writes a mark as ``\\ufdd0...`` text that JSON then escapes again.
    marks = SurrogateMarks()
    carried = json.loads(marks.carry('{"method":["x\\ud800y"]}'))["method"]
    sent = json.dumps({"message": f"input_value={carried!r}"}).encode()
    wired = marks.wire(sent)
    assert wired == json.dumps({"message": "input_value=['x\\ud800y']"}).encode()


# ---- the guard: no float sum() and no Python-only regex class in the api
#
# A guard so two classes of TS-parity bug do not come back into the api.
#
# * **Float sums.** Python's ``sum()`` over floats is compensated (and ``math.fsum``
#   exact), while TS folds left with ``reduce((a, b) => a + b, 0)`` or a ``+=`` loop,
#   so a total can differ in its last digit and flip a label. A float total goes
#   through ``core.js_number.js_sum``. A builtin ``sum(`` is allowed only when its
#   terms are provably integers (``1``, ``int(…)``, ``len(…)``) or the line says why
#   with ``# js: int sum``; ``math.fsum``, ``statistics`` and ``numpy`` are not used.
# * **Regex semantics.** A pattern that ports a JS regex has JS's meaning. Python's
#   ``\s`` is not JS's (it misses U+FEFF and takes U+001C to U+001F and U+0085), so
#   no pattern spells ``\s`` or ``\S``: it uses ``core.js_text.JS_WS``. ``\d``,
#   ``\w``, ``\b`` and ``re.I`` are Unicode in Python and ASCII in JS (no long s
#   U+017F to ``s`` or Kelvin sign U+212A to ``k`` fold without ``/u``), so they
#   need ``re.ASCII``. A line may opt out with a marker comment naming why:
#   ``# js: /u`` for a port of a JS ``/u`` regex, ``# js: python-only`` for a
#   pattern no TS twin has.

API = Path(__file__).resolve().parents[2] / "foodable_api"

_RE_CALLS = {
    # name: index of the positional flags argument
    "compile": 1,
    "search": 2,
    "match": 2,
    "fullmatch": 2,
    "findall": 2,
    "finditer": 2,
    "split": 3,
    "sub": 4,
    "subn": 4,
}
_ASCII = {"A", "ASCII"}
_IGNORECASE = {"I", "IGNORECASE"}
_SUM_MARKER = "# js: int sum"
_RE_MARKERS = ("# js: /u", "# js: python-only")


@dataclass(frozen=True)
class Hit:
    path: str
    line: int
    why: str

    def __str__(self) -> str:
        return f"{self.path}:{self.line}: {self.why}"


def _escapes(text: str) -> set[str]:
    """The letters after each regex backslash escape in ``text``."""
    out: set[str] = set()
    i = 0
    while i < len(text):
        if text[i] == "\\" and i + 1 < len(text):
            out.add(text[i + 1])
            i += 2
            continue
        i += 1
    return out


type Consts = dict[str, ast.expr]


def _module_consts(tree: ast.Module) -> Consts:
    """Module-level ``NAME = <expr>``, so a pattern or flag built from a named
    piece (``NUMERIC_SOURCE + r"\\Z"``, ``_ASCII_I``) is read through it."""
    out: Consts = {}
    for stmt in tree.body:
        if (
            isinstance(stmt, ast.Assign)
            and len(stmt.targets) == 1
            and isinstance(stmt.targets[0], ast.Name)
        ):
            out[stmt.targets[0].id] = stmt.value
        elif (
            isinstance(stmt, ast.AnnAssign)
            and isinstance(stmt.target, ast.Name)
            and stmt.value is not None
        ):
            out[stmt.target.id] = stmt.value
    return out


def _walk(
    node: ast.AST, consts: Consts, seen: frozenset[str] = frozenset()
) -> Iterator[ast.AST]:
    for n in ast.walk(node):
        yield n
        if isinstance(n, ast.Name) and n.id in consts and n.id not in seen:
            yield from _walk(consts[n.id], consts, seen | {n.id})


def _strings(node: ast.AST, consts: Consts) -> str:
    """Every string constant inside ``node`` (an f-string's literal parts too)."""
    return "".join(
        n.value
        for n in _walk(node, consts)
        if isinstance(n, ast.Constant) and isinstance(n.value, str)
    )


def _flag_names(node: ast.AST | None, consts: Consts) -> set[str]:
    if node is None:
        return set()
    nodes = list(_walk(node, consts))
    return {n.attr for n in nodes if isinstance(n, ast.Attribute)} | {
        n.id for n in nodes if isinstance(n, ast.Name)
    }


def _inline_flags(pattern: str) -> set[str]:
    out: set[str] = set()
    i = pattern.find("(?")
    while i != -1:
        j = i + 2
        while j < len(pattern) and pattern[j] in "aiLmsux":
            out.add(pattern[j])
            j += 1
        i = pattern.find("(?", i + 2)
    return out


def _marked(
    lines: list[str],
    spans: list[tuple[int, int]],
    node: ast.AST,
    markers: tuple[str, ...],
) -> bool:
    """A marker on any line of the innermost simple statement holding ``node`` (the
    formatter may move a trailing comment to the statement's last line)."""
    at = getattr(node, "lineno", 1)
    first, last = min(
        (span for span in spans if span[0] <= at <= span[1]),
        key=lambda span: span[1] - span[0],
        default=(at, getattr(node, "end_lineno", at) or at),
    )
    return any(m in lines[n - 1] for n in range(first, last + 1) for m in markers)


def _integer_terms(call: ast.Call) -> bool:
    if not call.args:
        return False
    arg = call.args[0]
    term = arg.elt if isinstance(arg, ast.GeneratorExp | ast.ListComp) else None
    if term is None:
        return False
    if isinstance(term, ast.Constant) and type(term.value) is int:
        return True
    return (
        isinstance(term, ast.Call)
        and isinstance(term.func, ast.Name)
        and term.func.id in {"int", "len"}
    )


def scan(source: str, path: str) -> Iterator[Hit]:
    lines = source.split("\n")  # ast counts \n only, not U+2028 or U+0085
    tree = ast.parse(source)
    consts = _module_consts(tree)
    spans = [
        (n.lineno, n.end_lineno or n.lineno)
        for n in ast.walk(tree)
        if isinstance(n, ast.stmt)
        and not isinstance(
            n,
            ast.FunctionDef
            | ast.AsyncFunctionDef
            | ast.ClassDef
            | ast.If
            | ast.For
            | ast.AsyncFor
            | ast.While
            | ast.With
            | ast.AsyncWith
            | ast.Try
            | ast.Match,
        )
    ]
    for node in ast.walk(tree):
        if isinstance(node, ast.Import | ast.ImportFrom):
            names = (
                [a.name for a in node.names]
                if isinstance(node, ast.Import)
                else [node.module or ""]
            )
            for name in names:
                if name.split(".")[0] in {"statistics", "numpy"}:
                    yield Hit(path, node.lineno, f"imports {name}")
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name) and func.id == "sum":
            if not _integer_terms(node) and not _marked(
                lines, spans, node, (_SUM_MARKER,)
            ):
                yield Hit(path, node.lineno, "builtin sum() of terms not provably int")
            continue
        if not (
            isinstance(func, ast.Attribute)
            and isinstance(func.value, ast.Name)
            and func.value.id in {"re", "math"}
        ):
            continue
        if func.value.id == "math":
            if func.attr == "fsum":
                yield Hit(path, node.lineno, "math.fsum()")
            continue
        flags_at = _RE_CALLS.get(func.attr)
        if flags_at is None or not node.args:
            continue
        # ``[\s\S]`` is any character in both languages.
        pattern = (
            _strings(node.args[0], consts).replace(r"[\s\S]", "").replace(r"[\S\s]", "")
        )
        flags_node = next((k.value for k in node.keywords if k.arg == "flags"), None)
        if flags_node is None and len(node.args) > flags_at:
            flags_node = node.args[flags_at]
        flags = _flag_names(flags_node, consts)
        inline = _inline_flags(pattern)
        ascii_ = bool(flags & _ASCII) or "a" in inline
        escapes = _escapes(pattern)
        if _marked(lines, spans, node, _RE_MARKERS):
            continue
        if escapes & {"s", "S"}:
            yield Hit(path, node.lineno, "\\s in a pattern (use JS_WS)")
        if not ascii_:
            if escapes & {"d", "D", "w", "W", "b", "B"}:
                yield Hit(path, node.lineno, "\\d, \\w or \\b without re.ASCII")
            if flags & _IGNORECASE or "i" in inline:
                yield Hit(path, node.lineno, "re.I without re.ASCII")


def scan_api() -> list[Hit]:
    hits: list[Hit] = []
    for file in sorted(API.rglob("*.py")):
        rel = str(file.relative_to(API.parent))
        hits.extend(scan(file.read_text(), rel))
    return hits


def test_no_float_sum_or_python_only_regex_class_in_the_api() -> None:
    hits = scan_api()
    assert not hits, "\n".join(str(h) for h in hits)


def test_the_guard_flags_each_class_and_honours_its_markers() -> None:
    src = "\n".join(
        [
            "import re",
            "a = sum(x.portions for x in xs)",
            "b = sum(1 for x in xs)",
            "c = sum(int(x) for x in xs)",
            "d = sum(x.count for x in xs)  # js: int sum",
            r"e = re.compile(r'\s+')",
            r"f = re.compile(r'\d+')",
            r"g = re.compile(r'\d+', re.ASCII)",
            "h = re.compile('step', re.I)",
            "i = re.compile('step', re.I | re.A)",
            r"j = re.compile(r'\w+', re.I)  # js: /u",
            r"k = re.sub(r'\\s', '', t)",
            "AI = re.I | re.A",
            r"SRC = r'\d+'",
            "import statistics",
            "m = math.fsum(xs)",
            "n = re.compile('step', AI)",
            r"o = re.compile(SRC + r'\Z')",
            r"q = re.compile(r'<p>([\s\S]*?)</p>', re.I | re.A)",
        ]
    )
    got = sorted((h.line, h.why) for h in scan(src, "x.py"))
    assert got == [
        (2, "builtin sum() of terms not provably int"),
        (6, "\\s in a pattern (use JS_WS)"),
        (7, "\\d, \\w or \\b without re.ASCII"),
        (9, "re.I without re.ASCII"),
        (15, "imports statistics"),
        (16, "math.fsum()"),
        (18, "\\d, \\w or \\b without re.ASCII"),
    ]
