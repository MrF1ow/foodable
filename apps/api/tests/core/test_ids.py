"""core/ids.py: random ids, and the parity scheme TS's ``newId()`` uses.

The pinned literals were printed by ``apps/server/src/domain/ids.ts`` under bun 1.4.4
(``FOODABLE_PARITY_IDS=1 FOODABLE_PARITY_RUN=1``), so a Python replay makes the ids a TS
recording made.
"""

from collections.abc import Iterator

import pytest

from foodable_api.core.clock import PARITY_IDS_ENV
from foodable_api.core.ids import (
    PARITY_ID_NAMESPACE,
    new_id,
    secret_bytes,
    set_parity_call,
)


@pytest.fixture(autouse=True)
def _reset(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.delenv(PARITY_IDS_ENV, raising=False)
    yield
    set_parity_call(0)


def test_the_parity_namespace_is_the_ts_one() -> None:
    assert PARITY_ID_NAMESPACE == "887d0ea7-3a11-5c73-9e62-07b97e42f916"


def test_with_no_parity_env_set_every_id_is_a_fresh_random_uuid4() -> None:
    ids = {new_id() for _ in range(50)}
    assert len(ids) == 50
    assert all(len(i) == 36 and i[14] == "4" for i in ids)


def test_a_value_other_than_1_keeps_ids_random(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv(PARITY_IDS_ENV, "true")
    set_parity_call(0)
    assert new_id() != "ae5b4d7a-564d-5a28-ae18-5ec418708e98"


def test_in_a_parity_run_ids_are_the_ones_ts_makes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(PARITY_IDS_ENV, "1")
    set_parity_call(0)
    assert [new_id(), new_id(), new_id()] == [
        "ae5b4d7a-564d-5a28-ae18-5ec418708e98",
        "ad623a42-19dd-5c47-bc70-403c7f3b8b21",
        "9599d65a-c17b-5d63-8664-458d0d2aa46d",
    ]
    set_parity_call(7)
    assert [new_id(), new_id()] == [
        "9e5736de-6919-5e42-8e75-6414455102a7",
        "effe04fa-4bb5-5367-8b15-9df1a6dce8e6",
    ]
    set_parity_call(123)
    assert new_id() == "e7b69946-4eed-5836-9bee-ccea5fb9eee3"
    set_parity_call(0)
    assert new_id() == "ae5b4d7a-564d-5a28-ae18-5ec418708e98"


def test_parity_ids_are_ignored_outside_a_test_or_a_parity_run(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(PARITY_IDS_ENV, "1")
    monkeypatch.setenv("APP_ENV", "production")
    set_parity_call(0)
    assert new_id()[14] == "4"


def test_secret_bytes_are_random_unless_parity_then_the_ts_bytes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    a, b = secret_bytes(32), secret_bytes(32)
    assert len(a) == 32
    assert a != b
    monkeypatch.setenv(PARITY_IDS_ENV, "1")
    set_parity_call(7)
    assert secret_bytes(32).hex() == (
        "f2a8e259103a995b35c8f32d1ea7cfc8731b03d55cb7dcba7c95e04cf706ead6"
    )
    assert secret_bytes(8).hex() == "25876f10078da7a1"
