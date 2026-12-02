"""``js_text``: an /mcp body read as the TS transport reads it, checked against Bun.

The TS transport decodes the body with ``new TextDecoder()`` (the SDK's
``readRequestBody``) and parses it with ``JSON.parse``, which keeps a lone surrogate;
``JSON.stringify`` writes one back as its escape.
"""

import json
import random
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
