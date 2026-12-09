"""``a.localeCompare(b)`` as Bun answers it: ICU's root collation for en-US.

The TS server sorts food, store and recipe names with ``localeCompare``, which orders
by letters first and case and accents after ("apple" < "Banana" < "banana" is wrong;
"apple" < "banana" < "Banana" is ICU's). Python's ``<`` orders by code point, so a
list sorted with it reads differently. This module compares the way ICU does, in
three levels (base letters, then accents, then case), from a table generated from
Bun's own collator (``collation_table.py``). Strings are compared in NFD, so a
precomposed letter and its decomposed spelling are equal, as ICU has them.

Covered: every assigned character of the BMP but the Han ideographs, the Hangul
syllables (compared through their jamo) and private use, plus the math letters and
the emoji; compatibility forms (full-width, circled and math letters, ligatures such
as ``ﬁ``) weigh as their letters and are told apart at the case level; and the
expansions a food name meets (``æ`` is ``ae`` and ``ß`` is ``ss`` at the base
level, told apart at the accent level). A character outside the table, a Han
ideograph above all, sorts after everything in it, by code point: ICU puts the Han
ideographs in radical-stroke order, which needs the Unihan data and is not modelled,
nor are contractions or Thai's vowel reordering. The bun-differential test (``tests/core/test_collation.py``) holds the
table and the comparison to Bun's.
"""

import functools
import unicodedata
from collections.abc import Callable
from typing import Any

from foodable_api.core.collation_table import IGNORABLE, MARKS, PRIMARY

type Weights = tuple[int, int, int]

# Above every secondary a base character has, so a mark always outweighs none.
_MARK_SECONDARY_BASE = 1000
_UNKNOWN_PRIMARY_BASE = 1_000_000
# Above every mark: what tells an expansion ("æ") from its letters ("ae").
_EXPANSION_SECONDARY = 5000
_EXPANSIONS = {"æ": "ae", "Æ": "AE", "œ": "oe", "Œ": "OE", "ß": "ss", "ẞ": "SS"}


def _load() -> tuple[dict[str, Weights], dict[str, tuple[int, int]], frozenset[str]]:
    chars: dict[str, Weights] = {}
    p = s = t = 0
    for at in range(0, len(PRIMARY), 2):
        code, char = PRIMARY[at], PRIMARY[at + 1]
        if code == "1":
            p, s, t = p + 1, 0, 0
        elif code == "2":
            s, t = s + 1, 0
        elif code == "3":
            t += 1
        chars[char] = (p, s, t)
    marks: dict[str, tuple[int, int]] = {}
    ms = mt = 0
    for at in range(0, len(MARKS), 3):
        code, char = MARKS[at], MARKS[at + 2]
        if code == "2":
            ms, mt = ms + 1, 0
        elif code == "3":
            mt += 1
        marks[char] = (_MARK_SECONDARY_BASE + ms, mt)
    return chars, marks, frozenset(IGNORABLE)


_CHARS, _MARKS, _IGNORABLE = _load()

# A compatibility character that stands for several ("½" is "1", fraction slash, "2"): ICU weighs its
# letters, told apart from them at the case level.
_COMPAT_TERTIARY = 20
_COMPAT: dict[str, str] = {
    char: unicodedata.normalize("NFKD", char)
    for char in _CHARS
    if len(unicodedata.normalize("NFKD", char)) > 1
}


@functools.lru_cache(maxsize=8192)
def sort_key(text: str) -> tuple[tuple[int, ...], tuple[int, ...], tuple[int, ...]]:
    """The three weight lists ICU compares, one level after the other."""
    primary: list[int] = []
    secondary: list[int] = []
    tertiary: list[int] = []
    for char in unicodedata.normalize("NFD", text):
        if char in _IGNORABLE:
            continue
        compat = _COMPAT.get(char)
        if compat is not None:
            for part in compat:
                weights = _CHARS.get(part)
                if weights is None:
                    mark = _MARKS.get(part)
                    if mark is not None:
                        secondary.append(mark[0])
                        tertiary.append(mark[1] + _COMPAT_TERTIARY)
                    continue
                primary.append(weights[0])
                secondary.append(weights[1])
                tertiary.append(weights[2] + _COMPAT_TERTIARY)
            continue
        weights = _CHARS.get(char) if char not in _EXPANSIONS else None
        if weights is not None:
            primary.append(weights[0])
            secondary.append(weights[1])
            tertiary.append(weights[2])
            continue
        letters = _EXPANSIONS.get(char)
        if letters is not None:
            for at, letter in enumerate(letters):
                weights = _CHARS[letter]
                primary.append(weights[0])
                secondary.append(weights[1])
                tertiary.append(weights[2])
                if at == 0:
                    secondary.append(_EXPANSION_SECONDARY)
                    tertiary.append(0)
            continue
        mark = _MARKS.get(char)
        if mark is not None:
            secondary.append(mark[0])
            tertiary.append(mark[1])
            continue
        primary.append(_UNKNOWN_PRIMARY_BASE + ord(char))
        secondary.append(0)
        tertiary.append(0)
    return tuple(primary), tuple(secondary), tuple(tertiary)


def locale_compare(a: str, b: str) -> int:
    """``a.localeCompare(b)``: -1, 0 or 1."""
    if a == b:
        return 0
    ka, kb = sort_key(a), sort_key(b)
    return -1 if ka < kb else 1 if ka > kb else 0


def by_locale[T](text: Callable[[T], str]) -> Callable[[T], Any]:
    """A ``sort`` key ordering items by ``text(item)`` as ``localeCompare`` does
    (Python's sort is stable, as JS's is, so equal names keep their order)."""
    return lambda item: sort_key(text(item))
