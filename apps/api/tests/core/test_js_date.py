"""``core/js_date`` is JavaScriptCore's ``Date.parse``, ``Date.UTC`` and
``toISOString``, checked against Bun over a generated corpus (offset forms, dates, and local
times in New York, fuzzed)."""

import itertools
import os
import sys
import time
from collections.abc import Iterator

import pytest

from foodable_api.core import js_date
from foodable_api.core.js_number import number_to_string
from tests.support.bun_eval import bun_eval

PARSE = "return input.map((s) => { const t = Date.parse(s); return Number.isNaN(t) ? null : t; });"


def _offset_forms() -> list[str]:
    dates = ["2026-11-29", "2026-02-30", "2026-02-31", "2026-02-32", "2026-13-01",
             "2026-00-01", "2026-01-00", "0000-01-01", "0099-12-31", "9999-12-31",
             "0100-03-01", "+275760-09-13", "-271821-04-20", "+010000-01-01"]  # fmt: skip
    hours = ["00", "23", "24", "25", "99"]
    minutes = ["00", "59", "60"]
    seconds = ["", ":00", ":59", ":60"]
    fractions = ["", ".5", ".123456", "."]
    zones = ["Z", "z", "+00:00", "-00:00", "+23:59", "+24:00", "+05:60", "+99:99",
             "+0530", "+2359", "+2400", "+0560", "-0000", "+14:00", "-23:59"]  # fmt: skip
    return [
        f"{d}T{h}:{m}{s}{f}{z}"
        for d, h, m, s, f, z in itertools.product(
            dates, hours, minutes, seconds, fractions, zones
        )
    ]


def _date_forms() -> list[str]:
    years = ["2026", "0000", "0050", "1970", "9999", "+010000", "-000001", "-000000",
             "+275760", "+275761", "-271821"]  # fmt: skip
    rest = ["", "-01", "-11", "-13", "-11-29", "-02-29", "-02-30", "-04-31", "-11-31",
            "-11-32", "-09-13", "-04-20", "-04-19", "Z", "-11-29Z"]  # fmt: skip
    odd = ["2026-11-29T08:30.5Z", "2026-11-29t08:30:00Z", "2026-1-29", "2026-11-29 ",
           " 2026-11-29", "2026/11/29", "", "12", "2026-11-29T24:00:00Z",
           "2026-11-29T24:00:00.001Z", "0049Z", "0050-11-29Z", "0099-12-31z",
           "0100Z", "+000050Z", "+000000Z", "-000001Z", "2026-11-29z"]  # fmt: skip
    return [y + r for y in years for r in rest] + odd


@pytest.fixture
def new_york() -> Iterator[None]:
    """This process's local time is New York's, as the Bun child's is."""
    before = os.environ.get("TZ")
    os.environ["TZ"] = "America/New_York"
    time.tzset()
    yield
    if before is None:
        del os.environ["TZ"]
    else:
        os.environ["TZ"] = before
    time.tzset()


def _left_alone(text: str) -> bool:
    """Forms Bun's fallback parser reads that the api leaves to None (js_date's
    docstring): year -000000, space around a bare date, a lone number."""
    return text.startswith("-000000") or text != text.strip() or text == "12"


@pytest.mark.usefixtures("new_york")
def test_date_parse_reads_offsets_and_dates_as_bun_does() -> None:
    corpus = [*_offset_forms(), *_date_forms()]
    got = bun_eval(PARSE, corpus, tz="America/New_York")
    mine = [js_date.parse_ms(s) for s in corpus]
    wrong = [
        (s, m, g)
        for s, m, g in zip(corpus, mine, got, strict=True)
        if m != g and not (m is None and _left_alone(s))
    ]
    assert wrong == []


@pytest.mark.usefixtures("new_york")
def test_a_local_time_is_read_in_the_process_s_zone_as_bun_reads_it() -> None:
    days = ["2026-11-29", "2026-03-08", "2026-11-01", "2026-02-30", "1969-12-31",
            "0100-01-01", "9999-12-31"]  # fmt: skip
    clocks = ["T00:00", "T01:59:59", "T02:30", "T03:00:00", "T08:30:00.25",
              "T23:59:59", "T24:00", " 08:30", " 08:30:00Z", " 08:30-05:00"]  # fmt: skip
    corpus = [d + c for d in days for c in clocks]
    corpus += ["2026/11/29", "11/29/2026", "Nov 29, 2026", "29 November 2026"]
    got = bun_eval(PARSE, corpus, tz="America/New_York")
    mine = [js_date.parse_ms(s) for s in corpus]
    # The second 01:59:59 of the repeated hour on 2026-11-01: macOS's ``mktime`` picks
    # the other one, so the api's instant differs there. Linux compares every input.
    mac = sys.platform == "darwin"
    _ambiguous_here: set[str] = {"2026-11-01T01:59:59"} if mac else set()
    # The api reads a form Bun reads, or leaves it (None) as its docstring says;
    # never a different instant, and never one where Bun reads none.
    wrong = [
        (s, m, g)
        for s, m, g in zip(corpus, mine, got, strict=True)
        if m != g and m is not None and s not in _ambiguous_here
    ]
    assert wrong == []
    # macOS's ``mktime`` also refuses every local time in the year 100 (the ten
    # ``0100-01-01`` inputs), which Linux reads, so the api leaves those to None there.
    left = 7 + (len([s for s in corpus if s.startswith("0100-")]) if mac else 0)
    assert sum(m is not None for m in mine) >= len(corpus) - left


def test_date_utc_and_to_iso_string_are_bun_s() -> None:
    fields = [
        [y, mo, d, h, mi]
        for y in (-271821, -1, 0, 50, 99, 100, 1969, 2026, 9999, 10000, 275760)
        for mo in (-1, 0, 11, 12, 25)
        for d in (0, 1, 31, 32, 400)
        for h in (0, 23, 24, -1)
        for mi in (0, 59.9, 1e9)
    ]
    got = bun_eval(
        """return input.map((f) => {
            const t = Date.UTC(...f);
            return [String(t), Number.isNaN(t) ? null : new Date(t).toISOString()];
        });""",
        fields,
    )
    mine: list[list[str | None]] = []
    for f in fields:
        t = js_date.utc(*f)
        mine.append([number_to_string(t), None if t != t else js_date.iso_string(t)])
    assert [
        (f, m, g) for f, m, g in zip(fields, mine, got, strict=True) if m != g
    ] == []


def test_printing_an_invalid_date_raises_what_javascript_raises() -> None:
    with pytest.raises(js_date.InvalidDateError, match="Invalid Date"):
        js_date.iso_string(js_date.utc(275761))


@pytest.mark.usefixtures("new_york")
def test_named_month_dates_take_the_separators_bun_takes() -> None:
    # JSC skips its own whitespace set between parts, and a wider one right after
    # a month name (NEL, U+180E, the line and paragraph separators).
    spaces = [" ", "\t", "\n", "\v", "\f", "\r", "\u00a0", "\u2028", "\u3000",
              "\u0085", "\u001c", "\ufeff", "\u2029", "\u180e", "\u2003"]  # fmt: skip
    forms = ["Nov{S}1, 2026", "Nov{S}1,{S}2026", "1{S}Nov{S}2026", "1{S}Nov,{S}2026",
             "Nov.{S}1{S}2026", "Nov 1,{S}{S}2026"]  # fmt: skip
    corpus = [f.replace("{S}", s) for s in spaces for f in forms]
    got = bun_eval(PARSE, corpus, tz="America/New_York")
    mine = [js_date.parse_ms(s) for s in corpus]
    diffs = [(s, a, b) for s, a, b in zip(corpus, mine, got, strict=True) if a != b]
    assert diffs == []
