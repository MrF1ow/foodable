"""The draft sweep: a draft past its 7 days goes, silently; a fresh draft, a saved
recipe and another household's draft stay; the registry runs it daily."""

from datetime import timedelta

import pytest

from foodable_api.domains.recipes import jobs
from foodable_api.registry import DOMAINS
from tests.core.conftest import HOUSEHOLD_ID, OTHER_HOUSEHOLD_ID, OTHER_OWNER_ID, RealDb
from tests.domains.kitchen.conftest import EGGS
from tests.domains.recipes.conftest import api_step


def _draft(name: str) -> dict[str, object]:
    return {
        "op": "import",
        "name": name,
        "yield": 1,
        "text": f"{name}\n2 eggs",
        "lines": [{"name": "eggs", "amount": 2, "unit": "each", "food": EGGS}],
    }


async def test_only_drafts_past_their_expiry_are_swept(kitchen: RealDb) -> None:
    for name in ("Old draft", "New draft"):
        assert await api_step(_draft(name)) == "ok"
    assert await api_step({"op": "create", "name": "Saved", "yield": 1}) == "ok"
    kitchen.execute(
        "update public.recipes set draft_expires_at = now() - interval '1 minute' "
        "where name = 'Old draft'"
    )
    kitchen.execute(
        "insert into public.recipes (household_id, creator_id, name, yield_portions, "
        "verification, draft_expires_at) values (%s, %s, 'Theirs', 1, 'unverified', "
        "now() - interval '1 day')",
        (OTHER_HOUSEHOLD_ID, OTHER_OWNER_ID),
    )
    assert await jobs.sweep_expired_drafts() == 2
    assert kitchen.rows(
        "select name from public.recipes where household_id = %s order by name",
        (HOUSEHOLD_ID,),
    ) == [("New draft",), ("Saved",)]
    assert kitchen.scalar("select count(*) from public.recipe_imports") == 1
    # A second run finds nothing more.
    assert await jobs.sweep_expired_drafts() == 0


async def test_expired_fetch_memory_is_swept_and_a_410_is_kept(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(jobs, "FETCH_MEMORY_SWEEP_BATCH", 2)
    for i, (h, expires) in enumerate(
        [(HOUSEHOLD_ID, "-1 minute")] * 3
        + [(HOUSEHOLD_ID, "1 day"), (OTHER_HOUSEHOLD_ID, "-1 day")]
    ):
        kitchen.execute(
            "insert into public.fetch_host_refusals (household_id, host, status, "
            "refused_at, expires_at) values (%s, %s, 403, now() - interval '8 days', "
            "now() + %s::interval)",
            (h, f"h{i}.example", expires),
        )
    for i, (status, expires) in enumerate(
        [(404, "-1 minute"), (404, "-2 days"), (404, "1 day"), (410, None)]
    ):
        kitchen.execute(
            "insert into public.dead_links (household_id, url_hash, url, status, "
            "seen_at, expires_at) values (%s, %s, %s, %s, now() - interval '31 days', "
            "now() + %s::interval)",
            (HOUSEHOLD_ID, f"{i:064x}", f"https://gone.example/{i}", status, expires),
        )
    # Four expired refusals (two batches and a short one), two expired 404s.
    assert await jobs.sweep_fetch_memory() == 6
    assert kitchen.rows("select host from public.fetch_host_refusals") == [
        ("h3.example",)
    ]
    assert kitchen.rows(
        "select status, expires_at is null from public.dead_links order by status"
    ) == [(404, False), (410, True)]
    assert await jobs.sweep_fetch_memory() == 0


def test_the_recipes_domain_runs_both_sweeps_daily() -> None:
    (recipes,) = [d for d in DOMAINS if d.name == "recipes"]
    assert recipes.jobs == (jobs.DRAFT_SWEEP_JOB, jobs.FETCH_MEMORY_SWEEP_JOB)
    assert jobs.DRAFT_SWEEP_JOB.name == "recipe-draft-sweep"
    assert jobs.DRAFT_SWEEP_JOB.every == timedelta(days=1)
    assert jobs.FETCH_MEMORY_SWEEP_JOB.every == timedelta(days=1)
    assert jobs.FETCH_MEMORY_SWEEP_JOB.first_after == timedelta(seconds=60)
