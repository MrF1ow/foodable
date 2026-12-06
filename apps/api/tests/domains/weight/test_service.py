"""The weight service: units and texts as the TypeScript server has them, and its rows
read back across the two servers."""

import asyncio
from pathlib import Path
from typing import Any

import pytest

from foodable_api.core.actor import UserActor
from foodable_api.core.errors import ApiError
from foodable_api.core.js_number import number_to_string
from foodable_api.domains.weight import repository, service
from tests.core.conftest import (
    HOUSEHOLD_ID,
    OWNER_ID,
    RealDb,
    seed_household,
)
from tests.support.ts_server import run_ts, user_actor

OWNER = UserActor(OWNER_ID, HOUSEHOLD_ID)
AT = "2026-11-30T07:30:00.000Z"


@pytest.fixture
def seeded(real_db: RealDb) -> RealDb:
    seed_household(real_db)
    return real_db


def ts(real: RealDb, tmp_path: Path, body: str, **input_: Any) -> Any:
    return run_ts(
        real.owner_url,
        real.app_url,
        tmp_path,
        body,
        actor=user_actor(OWNER_ID, HOUSEHOLD_ID),
        **input_,
    )


def refusal(grams: float, unit: service.WeightUnit) -> str | None:
    try:
        service.assert_plausible(grams, unit)
    except ApiError as error:
        return str(error.detail)
    return None


# ---- units, against domain/units.ts and weight-write.ts


VALUES: list[tuple[float, service.WeightUnit]] = [
    (82.5, "kg"),
    (82.45, "kg"),
    (180, "lb"),
    (183.9, "lb"),
    (0.05, "kg"),
    (30, "lb"),
    (30, "kg"),
    (600, "kg"),
    (1200, "lb"),
    (44.1, "lb"),
    (19.9995, "kg"),
    # JavaScript's numbers: String(n) past 1e21, and grams that overflow to
    # Infinity (toGrams refuses that in the hint, assertPlausibleWeight's own).
    (1e21, "kg"),
    (1e308, "kg"),
    (1e308, "lb"),
]


def test_units_and_plausibility_read_as_the_typescript_server_s(
    tmp_path: Path,
) -> None:
    got = run_ts(
        "postgres://unused",
        "postgres://unused",
        tmp_path,
        """
const { toGrams, formatWeight } = await import(src + "/domain/units.ts");
const { assertPlausibleWeight } = await import(src + "/weight-write.ts");
return input.values.map(([value, unit]) => {
    const grams = toGrams(value, unit);
    let refused = null;
    try { assertPlausibleWeight(grams, unit); } catch (e) { refused = e.message; }
    return [String(grams), formatWeight(grams, unit), formatWeight(grams, unit === "kg" ? "lb" : "kg"), refused];
});
""",
        actor=user_actor(OWNER_ID, HOUSEHOLD_ID),
        values=VALUES,
    )
    mine: list[list[Any]] = []
    for value, unit in VALUES:
        grams = service.to_grams(value, unit)
        other: service.WeightUnit = "lb" if unit == "kg" else "kg"
        mine.append(
            [
                number_to_string(grams),
                service.format_weight(grams, unit),
                service.format_weight(grams, other),
                refusal(grams, unit),
            ]
        )
    assert mine == got


def test_escape_sequences_decode_as_the_typescript_server_decodes_them(
    tmp_path: Path,
) -> None:
    samples = [
        "plain",
        r"\u041f\u0456",
        r"pizza \u{1f355}",
        r"\ud83c\udf55 slice",
        r"\x41\x42",
        r"C:\users\note",
        r"\u{110000}",
    ]
    got = run_ts(
        "postgres://unused",
        "postgres://unused",
        tmp_path,
        """
const { decodeEscapeSequences } = await import(src + "/normalize.ts");
return input.samples.map((s) => decodeEscapeSequences(s));
""",
        actor=user_actor(OWNER_ID, HOUSEHOLD_ID),
        samples=samples,
    )
    assert [service.decode_escape_sequences(s) for s in samples] == got


# ---- across the two servers


async def test_a_weigh_in_the_api_writes_reads_back_through_the_typescript_adapter(
    seeded: RealDb, tmp_path: Path
) -> None:
    logged = await service.insert_weight(OWNER, OWNER_ID, 82500, AT, "fasted", None)
    got = ts(
        seeded,
        tmp_path,
        """
const { getWeightByDate } = await import(src + "/db/nutrition.ts");
return await getWeightByDate(input.userId, "2026-11-30", "UTC");
""",
        userId=OWNER_ID,
    )
    assert [
        (r["id"], r["weight_g"], r["notes"], r["idempotency_key"]) for r in got
    ] == [(str(logged.entry["id"]), 82500, "fasted", logged.entry["idempotency_key"])]


async def test_a_weigh_in_the_typescript_server_writes_and_changes_reads_back_through_the_api(
    seeded: RealDb, tmp_path: Path
) -> None:
    written = ts(
        seeded,
        tmp_path,
        """
const { insertWeight, updateWeight } = await import(src + "/db/nutrition.ts");
const { entry } = await insertWeight(input.userId, { weight_g: 81000, logged_at: input.at });
return await updateWeight(input.userId, entry.id, { notes: "after run \\\\u2713" });
""",
        userId=OWNER_ID,
        at=AT,
    )
    rows = await service.entries_between(
        OWNER, OWNER_ID, "2026-11-30", "2026-11-30", "UTC"
    )
    assert [(str(r["id"]), r["weight_g"], r["notes"]) for r in rows] == [
        (written["id"], 81000, "after run \u2713")
    ]
    again = await service.insert_weight(OWNER, OWNER_ID, 81000, AT, None, None)
    assert again.deduplicated
    assert str(again.entry["id"]) == written["id"]


async def test_two_concurrent_weigh_ins_with_one_key_store_one_row_and_both_answer_it(
    seeded: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """C268: a double submit (two tabs, a double click) with one idempotency key.
    Both requests miss each other's row on their first read and both insert; the
    unique index refuses the loser, which answers with the winner's entry, as
    ``insertWeight`` did. One row, one created answer and one deduplicated."""
    real_by_key = repository.by_key
    both_looked = asyncio.Barrier(2)

    async def look_then_wait(
        tx: Any, user_id: str, key: str, context: str = "look up weight"
    ) -> Any:
        found = await real_by_key(tx, user_id, key, context)
        if context == "look up weight":
            await both_looked.wait()
        return found

    monkeypatch.setattr(repository, "by_key", look_then_wait)
    first, second = await asyncio.wait_for(
        asyncio.gather(
            service.insert_weight(OWNER, OWNER_ID, 82500, AT, None, "tap-1"),
            service.insert_weight(OWNER, OWNER_ID, 82500, AT, None, "tap-1"),
        ),
        timeout=30,
    )
    assert sorted([first.deduplicated, second.deduplicated]) == [False, True]
    assert first.entry["id"] == second.entry["id"]
    assert seeded.rows(
        "select weight_g, idempotency_key from public.weight_log where user_id = %s",
        (OWNER_ID,),
    ) == [(82500, "tap-1")]
