"""``core/whatwg_url`` reads a host as Bun's ``new URL`` does, UTS 46 included: a
differential test against Bun on generated hosts."""

import random

from foodable_api.core import whatwg_url
from tests.support.bun_eval import bun_eval

_HOST_JS = """
return input.map((h) => {
    try {
        return new URL(`https://${h}/x`).host;
    } catch {
        return null;
    }
});
"""

# ASCII, mapped, deviation, bidi, joiner, mark, emoji, fullwidth and percent-encoded
# pieces, and pieces of A-labels, valid and not.
_PIECES = [*"abcXYZ09-._%-", "-", "xn--", "XN--", "xn---", "xn--a-", "xn--ls8h",
    "xn--tda", "-b", "xn--xn--", "-xn--", "ü", "é", "ß", "ς", "Σ", "א", "ب", "\u0661", "\u0660",
    "\u06f0", "\u200d", "\u200c", "\u094d", "\u0301", "☕", "🍋", "\ufe0f", "\u00ad", "。",
    "\uff45", "Ⅻ", "ﬀ", "İ", "ǅ", "\u2060", "\u3164", "⒈", "℡", "\u0640", "ㄱ", "a-", "--",
    "%C3%BC", "%E2"]  # fmt: skip
_TAILS = [".example", ".com", "", ".", ".рф"]


def _hosts(seed: int, count: int) -> list[str]:
    rng = random.Random(seed)  # noqa: S311 - a repeatable corpus, not a secret
    return [
        "".join(rng.choice(_PIECES) for _ in range(rng.randint(1, 8)))
        + rng.choice(_TAILS)
        for _ in range(count)
    ]


def test_a_host_is_read_as_buns_url_reads_it() -> None:
    hosts = _hosts(17, 6000)
    expected = bun_eval(_HOST_JS, hosts)
    diffs: list[tuple[str, str | None, str | None]] = []
    for host, want in zip(hosts, expected, strict=True):
        url = whatwg_url.parse(f"https://{host}/x")
        have = None if url is None else url.host
        if have != want:
            diffs.append((host, want, have))
    assert sum(1 for want in expected if want and "xn--" in want) > 1000
    assert diffs == []
