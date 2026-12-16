"""``request_reads``: what a view keeps from its own reads, for whom, and until when."""

import asyncio

import pytest

from foodable_api.core import request_reads
from foodable_api.core.actor import HouseholdActor, SystemActor, UserActor

ME = UserActor("00000000-0000-4000-8000-000000000001", "h1")
YOU = UserActor("00000000-0000-4000-8000-000000000002", "h1")
MINE_ELSEWHERE = UserActor("00000000-0000-4000-8000-000000000001", "h2")


class Reader:
    """A read that counts how often it ran and answers what it was given."""

    def __init__(self, *answers: list[str]) -> None:
        self.answers = list(answers)
        self.calls = 0

    async def __call__(self) -> list[str]:
        self.calls += 1
        return list(self.answers[min(self.calls, len(self.answers)) - 1])


async def test_outside_a_scope_every_ask_reads() -> None:
    read = Reader(["a"])
    for _ in range(3):
        assert await request_reads.once_list(ME, "h1", "things", read) == ["a"]
    assert read.calls == 3


async def test_inside_a_scope_the_first_ask_reads_and_the_rest_are_kept() -> None:
    read = Reader(["a", "b"], ["changed"])
    with request_reads.request_reads(ME, "h1"):
        first = await request_reads.once_list(ME, "h1", "things", read)
        second = await request_reads.once_list(ME, "h1", "things", read)
    assert (first, second, read.calls) == (["a", "b"], ["a", "b"], 1)


async def test_each_asker_gets_a_list_of_its_own() -> None:
    read = Reader(["a"])
    with request_reads.request_reads(ME, "h1"):
        first = await request_reads.once_list(ME, "h1", "things", read)
        first.append("changed by the first asker")
        assert await request_reads.once_list(ME, "h1", "things", read) == ["a"]
        # Not the list the read answered with either.
        again = await request_reads.once_list(ME, "h1", "things", read)
        again.clear()
        assert await request_reads.once_list(ME, "h1", "things", read) == ["a"]


async def test_a_single_value_is_kept_too() -> None:
    calls: list[int] = []

    async def read() -> tuple[str, int]:
        calls.append(1)
        return ("context", 1)

    with request_reads.request_reads(ME, "h1"):
        a = await request_reads.once_one(ME, "h1", "one", read)
        b = await request_reads.once_one(ME, "h1", "one", read)
    assert (a, b, len(calls)) == (("context", 1), ("context", 1), 1)


async def test_names_are_kept_apart() -> None:
    items, lines = Reader(["item"]), Reader(["line"])
    with request_reads.request_reads(ME, "h1"):
        assert await request_reads.once_list(ME, "h1", "items", items) == ["item"]
        assert await request_reads.once_list(ME, "h1", "lines", lines) == ["line"]


@pytest.mark.parametrize(
    "other", [YOU, MINE_ELSEWHERE, HouseholdActor("h1"), SystemActor()]
)
async def test_another_actor_or_household_neither_reads_from_nor_writes_to_the_memo(
    other: UserActor | HouseholdActor | SystemActor,
) -> None:
    mine, theirs = Reader(["mine"]), Reader(["theirs"])
    household_id = "h2" if other == MINE_ELSEWHERE else "h1"
    with request_reads.request_reads(ME, "h1"):
        assert await request_reads.once_list(ME, "h1", "things", mine) == ["mine"]
        # It reads for itself, and what it read is kept for nobody.
        assert await request_reads.once_list(other, household_id, "things", theirs) == [
            "theirs"
        ]
        assert await request_reads.once_list(other, household_id, "things", theirs) == [
            "theirs"
        ]
        assert theirs.calls == 2
        assert await request_reads.once_list(ME, "h1", "things", mine) == ["mine"]
        assert mine.calls == 1


async def test_the_same_person_asking_for_another_household_reads() -> None:
    read = Reader(["h1 rows"], ["h2 rows"])
    with request_reads.request_reads(ME, "h1"):
        assert await request_reads.once_list(ME, "h1", "things", read) == ["h1 rows"]
        assert await request_reads.once_list(ME, "h2", "things", read) == ["h2 rows"]
        assert await request_reads.once_list(ME, "h1", "things", read) == ["h1 rows"]
    assert read.calls == 2


@pytest.mark.parametrize(
    "actor", [HouseholdActor("h1"), SystemActor()], ids=["household", "system"]
)
async def test_a_scope_for_a_job_or_the_system_keeps_nothing(
    actor: HouseholdActor | SystemActor,
) -> None:
    read = Reader(["a"])
    with request_reads.request_reads(actor, "h1"):
        await request_reads.once_list(actor, "h1", "things", read)
        await request_reads.once_list(actor, "h1", "things", read)
    assert read.calls == 2


async def test_nothing_is_kept_after_the_scope_ends() -> None:
    read = Reader(["a"], ["b"])
    with request_reads.request_reads(ME, "h1"):
        await request_reads.once_list(ME, "h1", "things", read)
        scope = request_reads._scope.get()  # pyright: ignore[reportPrivateUsage]
        assert scope is not None
        assert scope.kept
    assert request_reads._scope.get() is None  # pyright: ignore[reportPrivateUsage]
    assert scope.kept == {}
    # A new scope starts empty; outside one, the read runs again.
    with request_reads.request_reads(ME, "h1"):
        assert await request_reads.once_list(ME, "h1", "things", read) == ["b"]
    assert await request_reads.once_list(ME, "h1", "things", read) == ["b"]
    assert read.calls == 3


async def test_the_scope_ends_when_the_view_fails() -> None:
    async def view() -> None:
        with request_reads.request_reads(ME, "h1"):
            await request_reads.once_list(ME, "h1", "things", Reader(["a"]))
            raise RuntimeError("the view failed")

    with pytest.raises(RuntimeError):
        await view()
    assert request_reads._scope.get() is None  # pyright: ignore[reportPrivateUsage]


async def test_a_failed_read_is_not_kept() -> None:
    attempts = 0

    async def flaky() -> list[str]:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            raise RuntimeError("read failed")
        return ["ok"]

    with request_reads.request_reads(ME, "h1"):
        with pytest.raises(RuntimeError):
            await request_reads.once_list(ME, "h1", "things", flaky)
        assert await request_reads.once_list(ME, "h1", "things", flaky) == ["ok"]


async def test_two_views_at_once_never_see_each_others_reads() -> None:
    async def view(actor: UserActor, household_id: str, name: str) -> list[str]:
        with request_reads.request_reads(actor, household_id):
            await request_reads.once_list(actor, household_id, "things", Reader([name]))
            await asyncio.sleep(0.01)  # the other view runs now
            return await request_reads.once_list(
                actor, household_id, "things", Reader(["read again"])
            )

    got = await asyncio.gather(
        view(ME, "h1", "mine"),
        view(YOU, "h1", "yours"),
        view(MINE_ELSEWHERE, "h2", "mine elsewhere"),
    )
    assert got == [["mine"], ["yours"], ["mine elsewhere"]]
