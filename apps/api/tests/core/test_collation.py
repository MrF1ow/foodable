"""``core/collation`` against Bun's ``localeCompare`` (bun-differential).

The table is Bun's own collator, regenerated here and compared byte for byte; the
comparison is checked on a generated corpus of names (letters in both cases, accents
precomposed and decomposed, digits, punctuation, spaces). With
``FOODABLE_WRITE_COLLATION=1`` the first test rewrites ``collation_table.py``.
"""

import json
import os
import random
import subprocess
import sys
from pathlib import Path

from foodable_api.core import collation_table
from foodable_api.core.collation import locale_compare, sort_key
from tests.support.bun_eval import bun_eval

# The generator: every assigned character of these ranges that is its own NFD (the
# BMP but for the Han ideographs, Hangul syllables and private use; the math
# letters; the emoji), sorted by Bun's collator and split into levels by its base,
# accent and variant strengths.
GENERATE = """
const ranges = [[0x0000,0x33ff],[0xa000,0xd7ff],[0xfb00,0xfffd],[0x1d400,0x1d7ff],
  [0x1f000,0x1faff]];
const chars = [];
for (const [a, b] of ranges) for (let c = a; c <= b; c++) {
  const s = String.fromCodePoint(c);
  if (/[\\p{Cn}\\p{Cs}\\p{Co}]/u.test(s)) continue;
  if (s.normalize("NFD") === s) chars.push(s);
}
const base = new Intl.Collator("en-US", {sensitivity: "base"});
const accent = new Intl.Collator("en-US", {sensitivity: "accent"});
const full = new Intl.Collator("en-US", {sensitivity: "variant"});
const cmp = (x, y) => full.compare(x, y) || (x < y ? -1 : x > y ? 1 : 0);
const prim = chars.filter((c) => base.compare(c, "") !== 0).sort(cmp);
let enc = ""; let prev = null;
for (const c of prim) {
  let code = "1";
  if (prev !== null) {
    if (base.compare(prev, c) !== 0) code = "1";
    else if (accent.compare(prev, c) !== 0) code = "2";
    else if (full.compare(prev, c) !== 0) code = "3";
    else code = "0";
  }
  enc += code + c; prev = c;
}
const ign = chars.filter((c) => base.compare(c, "") === 0);
const zero = ign.filter((c) => full.compare(c, "") === 0);
const marks = ign.filter((c) => full.compare(c, "") !== 0)
  .sort((x, y) => full.compare("a" + x, "a" + y) || (x < y ? -1 : 1));
let menc = ""; prev = null;
for (const c of marks) {
  const level = accent.compare(c, "") !== 0 ? "s" : "t";
  let code = "2";
  if (prev !== null) {
    if (accent.compare("a" + prev, "a" + c) !== 0) code = "2";
    else if (full.compare("a" + prev, "a" + c) !== 0) code = "3";
    else code = "0";
  }
  menc += code + level + c; prev = c;
}
return {primary: enc, marks: menc, ignorable: zero.join("")};
"""

TABLE = Path(collation_table.__file__)


def _write_table(table: dict[str, str]) -> None:
    def chunk(name: str, text: str) -> str:
        literal = ascii(text)[1:-1]
        parts: list[str] = []
        current = ""
        at = 0
        while at < len(literal):
            if literal[at] == "\\":
                size = {"x": 4, "u": 6, "U": 10}.get(literal[at + 1], 2)
                token = literal[at : at + size]
                at += size
                if token == "\\'":
                    token = "'"
            else:
                token = literal[at]
                at += 1
                if token == '"':
                    token = '\\"'
            if len(current) + len(token) > 76:
                parts.append(current)
                current = ""
            current += token
        parts.append(current)
        body = "\n".join(f'    "{part}"' for part in parts)
        return f"{name} = (\n{body}\n)\n"

    head, _, _ = TABLE.read_text(encoding="utf-8").partition("# fmt: off\n")
    TABLE.write_text(
        head
        + "# fmt: off\n"
        + chunk("PRIMARY", table["primary"])
        + "\n"
        + chunk("MARKS", table["marks"])
        + "\n"
        + chunk("IGNORABLE", table["ignorable"])
        + "# fmt: on\n",
        encoding="utf-8",
    )


def test_the_table_is_buns_collator() -> None:
    table = bun_eval(GENERATE)
    if os.environ.get("FOODABLE_WRITE_COLLATION") == "1":
        _write_table(table)
        subprocess.run(
            [sys.executable, "-c", "import foodable_api.core.collation_table"],
            check=True,
        )
        return
    assert table["primary"] == collation_table.PRIMARY
    assert table["marks"] == collation_table.MARKS
    assert table["ignorable"] == collation_table.IGNORABLE


def _corpus(seed: int, n: int) -> list[str]:
    rng = random.Random(seed)  # noqa: S311 - a repeatable corpus, not a secret
    pool = (
        list("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789")
        + list(" -_'&.,()/!?%+")
        + list("éèêëÉáàâäÄåçÇñÑöÖøØüÜíîïœæßÿ")
        + ["é", "ä", "ô", "\u00a0", "\u00ad", "\u200b"]
        + list("αβγΩжЖя€£°½")
        + ["🍎", "🥚", "🍞"]
    )
    words = [
        "eggs",
        "Eggs",
        "egg",
        "Apple",
        "apple",
        "Äpple",
        "Kirkland Large Eggs",
        "kirkland large eggs",
        "Crème fraîche",
        "creme fraiche",
        "Peanut butter",
        "peanut-butter",
        "Peanut Butter",
        "Milk",
        "milk 2%",
        "Milk (whole)",
        "1% milk",
        "10 eggs",
        "9 eggs",
        "Zucchini",
        "zucchini",
        "Ñame",
        "nachos",
    ]
    out = list(words)
    while len(out) < n:
        size = rng.randint(0, 8)
        out.append("".join(rng.choice(pool) for _ in range(size)))
    return out


def test_names_compare_as_bun_compares_them() -> None:
    names = _corpus(20261202, 500)
    rng = random.Random(7)  # noqa: S311 - a repeatable corpus, not a secret
    pairs = [(rng.choice(names), rng.choice(names)) for _ in range(4000)]
    pairs += [(a, b) for a in names[:23] for b in names[:23]]
    found = bun_eval(
        "return input.map(([a, b]) => Math.sign(a.localeCompare(b)));",
        pairs,
    )
    mine = [locale_compare(a, b) for a, b in pairs]
    wrong = [
        (a, b, theirs, ours)
        for (a, b), theirs, ours in zip(pairs, found, mine, strict=True)
        if theirs != ours
    ]
    assert wrong == [], json.dumps(wrong[:20], ensure_ascii=False)


def test_sorting_names_matches_bun() -> None:
    names = _corpus(99, 300)
    expected = bun_eval("return [...input].sort((a, b) => a.localeCompare(b));", names)
    from functools import cmp_to_key

    assert sorted(names, key=cmp_to_key(locale_compare)) == expected


# Names from scripts and forms outside the Latin core: full-width and circled and
# math letters, ligatures, newer emoji, and other scripts beside each other.
RARER_NAMES = [
    "\u5bff\u53f8",
    "\uae40\uce58",
    "\u3059\u3057",
    "\u30b9\u30b7",
    "\u062d\u0645\u0635",
    "\u05e9\u05e7\u05e9\u05d5\u05e7\u05d4",
    "\u0e15\u0e49\u0e21\u0e22\u0e33",
    "\u092a\u0928\u0940\u0930",
    "Pho",
    "ph\u1edf",
    "\xc9clair",
    "eclair",
    "\xd6live",
    "olive",
    "\U0001f355 pizza",
    "\U0001f951 avocado",
    "\U0001fad0 blueberries",
    "\U0001f9cb boba",
    "10 grain bread",
    "2% milk",
    "\xbd cup oats",
    "Caf\xe9",
    "cafe",
    "CAFE",
    "\xdf cake",
    "ss cake",
    "\u0104bc",
    "\u01c4em",
    "\u0133s",
    "\ufb01g",
    "\uff2dilk",
    "milk",
    "\u216b sauce",
    "tofu",
    "T\u014dfu",
    "ramen \u62c9\u9762",
    "ramen \u30e9\u30fc\u30e1\u30f3",
    "\u0152uf",
    "oeuf",
    "\ufb00",
    "\u03a9 water",
    "\u03c9 water",
    "\u0411\u043e\u0440\u0449",
    "\u0431\u043e\u0440\u0449",
    "\u1e31ale",
    "kale",
    "\xa0leek",
    "leek",
    "-dash",
    "_under",
    "#hash",
    "\u24b6pple",
    "apple",
    "\u24d0pple",
    "\u1d00pple",
    "\U0001d400pple",
    "\u13af",
    "\ua7b5eta",
    "\u01c5",
    "\u0574",
    "\u10d0",
    "\u1320",
    "\u182e",
    "\u2d30",
]


def test_rarer_scripts_and_compatibility_forms_sort_as_bun_sorts_them() -> None:
    expected = bun_eval(
        "return [...input].sort((a, b) => a.localeCompare(b));", RARER_NAMES
    )
    from functools import cmp_to_key

    assert sorted(RARER_NAMES, key=cmp_to_key(locale_compare)) == expected
    assert sorted(RARER_NAMES, key=sort_key) == expected
