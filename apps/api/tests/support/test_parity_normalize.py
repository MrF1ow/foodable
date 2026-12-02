"""The replay's normalizer writes what the TypeScript recorder's ``normalize.ts`` writes.

Each expected value is copied from a golden P2 recorded, so these pin the port to the
recording, not to itself.
"""

from tests.support.bun_eval import bun_eval
from tests.support.parity_normalize import (
    MintedIds,
    js_json,
    make_normalizer,
    normalize_rows,
)

INSTANT = "2026-11-30T14:00:00.000Z"


def test_a_written_timestamp_keeps_its_form_and_loses_its_clock() -> None:
    n = make_normalizer(INSTANT)
    assert (
        n.text("Water logged: 300 ml at 2026-11-30T13:59:00+00:00")
        == "Water logged: 300 ml at {{ts:+0d 08:59:00|YYYY-MM-DDTHH:MM:SS+00:00}}"
    )
    assert (
        n.text("UTC now: 2026-11-30T14:00:00.000Z.")
        == "UTC now: {{ts:+0d 09:00:00|YYYY-MM-DDTHH:MM:SS.fffZ}}."
    )


def test_a_date_becomes_days_from_the_frozen_local_day() -> None:
    n = make_normalizer(INSTANT)
    assert n.text("Monday 2026-11-30 09:00:00") == "Monday {{date:+0}} 09:00:00"
    assert n.text("No water logged on 2026-11-29.") == (
        "No water logged on {{date:-1}}."
    )


def test_a_month_and_day_are_days_from_the_frozen_local_day() -> None:
    n = make_normalizer(INSTANT)
    assert n.text("Nov 29") == "{{md:-1|Mon D}}"
    assert n.text("1 December") == "{{md:+1|D Month}}"


def test_the_household_offset_is_written_as_local() -> None:
    n = make_normalizer(INSTANT)
    assert n.text("2026-11-30 09:00:00-05") == (
        "{{ts:+0d 09:00:00|YYYY-MM-DD HH:MM:SS[local hh]}}"
    )


def test_ids_outside_the_seed_are_numbered_by_first_sight() -> None:
    n = make_normalizer(INSTANT)
    a = "9b4e1c3a-1111-4222-8333-444455556666"
    b = "9b4e1c3a-1111-4222-8333-444455557777"
    seed = "00000000-0000-4000-8000-010000000001"
    assert n.value({"b": [a, seed], "a": b}) == {
        "a": "{{id:1}}",
        "b": ["{{id:2}}", seed],
    }


def test_content_keys_become_a_digest() -> None:
    n = make_normalizer(INSTANT)
    key = "auto:" + "ab" * 32
    assert n.text(key) == "auto:{{digest}}"


def test_js_json_writes_numbers_and_text_as_json_stringify_does() -> None:
    assert js_json({"b": 2.0, "a": [1.5, None, True], "c": "é\n"}) == (
        '{"b":2,"a":[1.5,null,true],"c":"é\\n"}'
    )
    assert js_json(1e-7) == "1e-7"
    assert js_json(1e21) == "1e+21"


def test_rows_are_sorted_by_content_then_numbered() -> None:
    n = make_normalizer(INSTANT)
    first = "9b4e1c3a-1111-4222-8333-444455556666"
    second = "9b4e1c3a-1111-4222-8333-444455557777"
    rows = normalize_rows(
        {
            "water_log": {
                "inserted": [
                    {"id": second, "amount_ml": 300},
                    {"id": first, "amount_ml": 250},
                ]
            }
        },
        n,
        INSTANT,
    )
    assert rows == {
        "water_log": {
            "inserted": [
                {"amount_ml": 250, "id": "{{id:1}}"},
                {"amount_ml": 300, "id": "{{id:2}}"},
            ]
        }
    }


# ---- ids a recorded call minted, and raw digests (normalize.test.ts has the same)

MINTED = MintedIds(["log_water#1", "get_water#1", "log_weight#1"])
NEW_1_0 = "ab21511a-e4ce-5ddb-9f7b-30d33a2c5c06"  # uuid5 "1#0"
NEW_1_1 = "47272c2c-d95d-54f9-90ce-e7bd0f529471"  # uuid5 "1#1"
NEW_2_0 = "088743c0-de55-532d-b343-101a156869c9"  # uuid5 "2#0"
SQL_2_1 = "19055251-3f59-04c2-fa58-7f2bfadfbab7"  # md5 "2#1"
MADE_UP = "11111111-1111-4111-8111-111111111111"


def test_an_id_is_named_by_the_call_that_minted_it_and_its_ordinal() -> None:
    n = make_normalizer(INSTANT, minted=MINTED, up_to=2)
    assert n.text(f"{NEW_1_1} {NEW_1_0} {NEW_2_0} {SQL_2_1}") == (
        "{{id:get_water#1/1}} {{id:get_water#1/0}} {{id:log_weight#1/0}} "
        "{{id:log_weight#1/db1}}"
    )


def test_a_made_up_id_or_one_a_later_call_mints_is_numbered() -> None:
    n = make_normalizer(INSTANT, minted=MINTED, up_to=1)
    assert n.text(f"{NEW_2_0} {MADE_UP} {NEW_1_0}") == (
        "{{id:1}} {{id:2}} {{id:get_water#1/0}}"
    )


def test_a_mask_names_a_minted_id_and_no_other() -> None:
    n = make_normalizer(INSTANT, number_ids=False, minted=MINTED, up_to=2)
    assert n.text(f"{NEW_1_0} {MADE_UP}") == "{{id:get_water#1/0}} {{id}}"


def test_a_call_keeps_a_derived_key_s_digest() -> None:
    key = "auto:" + "ab" * 32
    assert make_normalizer(INSTANT, raw_digests=True).text(key) == key


# ---- against normalize.ts itself, on the text that tripped the port

ODD_TEXT = [
    "2026-02-29 and 2026-04-31 and 2026-11-31 and 0000-01-01 and 2026-13-01",
    "2026-11-29T08:30:00+05:60 then 2026-11-29T08:30:00+25:00",
    "2026-11-29T08:30:00+23:59 and 2026-11-29T08:30:00-0000 and 2026-11-29 08:30:00+00",
    "2026-11-29T08:30.5Z and 2026-11-29T24:00:00Z and 2026-11-29T24:00:01Z",
    "2026-03-08T07:30:00Z 2026-03-08T06:59:59.999Z 2026-11-01T05:30:00-05:00",
    "2026-11-01T01:30:00-04:00 2026-11-01T01:30:00-05:00 2026-11-30 09:00:00-0500",
    "9999-12-31 and 0099-12-31T00:00:00Z and 2026-11-30T14:00:00.123456789Z",
    "Feb 30, Sept 3, 31 Dec, Jan 1, 29 February, Dec 32, Nov 29",
    "e1.00000000-0000-4000-8000-010000000001.1796137200." + "a" * 64,
    "auto:" + "c" * 64 + " import:" + "d" * 64 + ":3",
]


def test_odd_dates_offsets_and_text_normalize_as_normalize_ts_does() -> None:
    got = bun_eval(
        """const { makeNormalizer } = await import(server + "/tests/parity/normalize.ts");
        return input.texts.map((t) => [
            makeNormalizer(input.instant).text(t),
            makeNormalizer(input.instant, { rawDigests: true, numberIds: false }).text(t),
        ]);""",
        {"texts": ODD_TEXT, "instant": INSTANT},
    )
    mine = [
        [
            make_normalizer(INSTANT).text(t),
            make_normalizer(INSTANT, raw_digests=True, number_ids=False).text(t),
        ]
        for t in ODD_TEXT
    ]
    assert mine == got


def test_keys_and_rows_sort_by_utf16_code_units_as_javascript_s_do() -> None:
    value = {"": 1, "\U0001f355": 2, "b": 3, "B": 4, "é": 5}
    rows = [{"t": ""}, {"t": "\U0001f355"}, {"t": "a\ud800"}, {"t": "a"}]
    got = bun_eval(
        """const { makeNormalizer } = await import(server + "/tests/parity/normalize.ts");
        const { normalizeRows } = await import(server + "/tests/parity/goldens.ts");
        const n = makeNormalizer(input.instant);
        return [
            JSON.stringify(n.value(input.value)),
            JSON.stringify(normalizeRows({ t: { inserted: input.rows } }, n, input.instant)),
        ];""",
        {"value": value, "rows": rows, "instant": INSTANT},
    )
    n = make_normalizer(INSTANT)
    assert [
        js_json(n.value(value)),
        js_json(normalize_rows({"t": {"inserted": rows}}, n, INSTANT)),
    ] == got
