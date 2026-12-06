"""The rules service: its four tables read back across the two servers."""

from pathlib import Path
from typing import Any

import pytest

from foodable_api.core.actor import UserActor
from foodable_api.core.db import DatabaseError
from foodable_api.core.errors import ApiError
from foodable_api.domains.rules import service
from foodable_api.domains.rules.schemas import PersonRowKind
from tests.core.conftest import (
    HOUSEHOLD_ID,
    MEMBER_ID,
    OWNER_ID,
    RealDb,
    seed_household,
)
from tests.support.ts_server import run_ts, user_actor

OWNER = UserActor(OWNER_ID, HOUSEHOLD_ID)
STORE_ID = "00000000-0000-4000-8000-030000000001"
OTHER_STORE_ID = "00000000-0000-4000-8000-030000000002"


@pytest.fixture
def seeded(real_db: RealDb) -> RealDb:
    seed_household(real_db)
    real_db.execute(
        "insert into public.grocery_stores (id, household_id, name) values (%s, %s, 'Costco')",
        (STORE_ID, HOUSEHOLD_ID),
    )
    return real_db


def ts(real: RealDb, tmp_path: Path, body: str) -> Any:
    return run_ts(
        real.owner_url,
        real.app_url,
        tmp_path,
        body,
        actor=user_actor(OWNER_ID, HOUSEHOLD_ID),
        householdId=HOUSEHOLD_ID,
        storeId=STORE_ID,
        userId=OWNER_ID,
    )


# ---- across the two servers


async def test_rules_the_api_adds_read_back_through_the_typescript_adapter(
    seeded: RealDb, tmp_path: Path
) -> None:
    store_rule = (
        await service.add_store_rule(OWNER, HOUSEHOLD_ID, STORE_ID, "Bulk eggs")
    )["id"]
    rule = (await service.add_person_rule(OWNER, HOUSEHOLD_ID, OWNER_ID, "No dairy"))[
        "id"
    ]
    allergen = (
        await service.add_allergen(OWNER, HOUSEHOLD_ID, OWNER_ID, "other", "Kiwi")
    )["id"]
    dislike = (await service.add_dislike(OWNER, HOUSEHOLD_ID, OWNER_ID, "Olives"))["id"]
    got = ts(
        seeded,
        tmp_path,
        """
const { liveRulesStore } = await import(src + "/db/rules.ts");
const store = liveRulesStore();
return {
    store: await store.listStoreRules(input.storeId),
    rules: await store.listPersonRules(input.householdId, input.userId),
    allergens: await store.listAllergens(input.householdId, input.userId),
    dislikes: await store.listDislikes(input.householdId, input.userId),
};
""",
    )
    assert got == {
        "store": [
            {
                "id": store_rule,
                "householdId": HOUSEHOLD_ID,
                "storeId": STORE_ID,
                "body": "Bulk eggs",
                "sortOrder": 0,
            }
        ],
        "rules": [
            {
                "id": rule,
                "householdId": HOUSEHOLD_ID,
                "userId": OWNER_ID,
                "body": "No dairy",
                "sortOrder": 0,
            }
        ],
        "allergens": [
            {
                "id": allergen,
                "householdId": HOUSEHOLD_ID,
                "userId": OWNER_ID,
                "allergen": "other",
                "otherLabel": "Kiwi",
            }
        ],
        "dislikes": [
            {
                "id": dislike,
                "householdId": HOUSEHOLD_ID,
                "userId": OWNER_ID,
                "displayName": "Olives",
            }
        ],
    }


async def test_rules_the_typescript_server_adds_read_back_through_the_api(
    seeded: RealDb, tmp_path: Path
) -> None:
    ts(
        seeded,
        tmp_path,
        """
const { liveRulesStore } = await import(src + "/db/rules.ts");
const rules = await import(src + "/domain/rules.ts");
const store = liveRulesStore();
const at = { householdId: input.householdId, userId: input.userId };
await rules.addStoreRule(store, { householdId: input.householdId, storeId: input.storeId, body: "Bulk eggs" });
await rules.addPersonRule(store, { ...at, body: "No dairy" });
await rules.addAllergen(store, { ...at, allergen: "sesame" });
await rules.addDislike(store, { ...at, displayName: "Olives" });
""",
    )
    # The api's next rule lands after the TypeScript one.
    await service.add_person_rule(OWNER, HOUSEHOLD_ID, OWNER_ID, "Leftovers Thursday")
    read = await service.household_rules(OWNER, HOUSEHOLD_ID)
    assert [(r.store_name, r.body) for r in read.store_rules] == [
        ("Costco", "Bulk eggs")
    ]
    olive = next(p for p in read.person if p.user_id == OWNER_ID)
    assert [r.body for r in olive.rules] == ["No dairy", "Leftovers Thursday"]
    assert [(a.allergen, a.other_label) for a in olive.allergens] == [("sesame", None)]
    assert olive.dislikes == ["Olives"]
    assert seeded.rows(
        "select body, sort_order from public.person_rules order by sort_order"
    ) == [("No dairy", 0), ("Leftovers Thursday", 1)]


async def test_a_malformed_row_id_fails_in_the_bun_adapters_words(
    seeded: RealDb,
) -> None:
    """``deleteRef``'s ``Failed to remove <label>: <message>``."""
    with pytest.raises(DatabaseError) as caught:
        await service.remove_person_row(OWNER, "dislikes", HOUSEHOLD_ID, OWNER_ID, "x")
    assert str(caught.value) == (
        'Failed to remove dislike: invalid input syntax for type uuid: "x"'
    )


# ---- d3bb0311's ``domain/rules.test.ts``: what each add keeps, and a removal
# reaching only its own person


def _bodies(real: RealDb, table: str, column: str) -> list[Any]:
    query = f"select {column} from public.{table} order by sort_order"  # noqa: S608
    return [r[0] for r in real.rows(query)]


async def test_a_store_rule_is_saved_trimmed_and_listed(seeded: RealDb) -> None:
    saved = await service.add_store_rule(
        OWNER, HOUSEHOLD_ID, STORE_ID, "  dairy is on the back wall  "
    )
    assert saved["body"] == "dairy is on the back wall"
    assert _bodies(seeded, "store_rules", "body") == ["dairy is on the back wall"]


async def test_an_empty_store_rule_is_refused(seeded: RealDb) -> None:
    with pytest.raises(ApiError, match=r"^Enter a store rule\.$"):
        await service.add_store_rule(OWNER, HOUSEHOLD_ID, STORE_ID, " ")


async def test_the_allergen_list_takes_peanut_once_and_refuses_an_unknown_code(
    seeded: RealDb,
) -> None:
    peanut = await service.add_allergen(OWNER, HOUSEHOLD_ID, OWNER_ID, "peanut", None)
    assert (peanut["allergen"], peanut["other_label"]) == ("peanut", None)
    with pytest.raises(ApiError, match=r"^Unknown allergen\.$"):
        await service.add_allergen(OWNER, HOUSEHOLD_ID, OWNER_ID, "gluten", None)
    with pytest.raises(ApiError, match="already listed"):
        await service.add_allergen(OWNER, HOUSEHOLD_ID, OWNER_ID, "peanut", None)
    assert [
        r[0] for r in seeded.rows("select allergen from public.member_allergens")
    ] == ["peanut"]


async def test_a_dislike_is_listed_for_the_member_trimmed(seeded: RealDb) -> None:
    saved = await service.add_dislike(OWNER, HOUSEHOLD_ID, OWNER_ID, " cilantro ")
    assert saved["display_name"] == "cilantro"


async def test_removing_a_person_s_rule_allergen_or_dislike_touches_only_that_person(
    seeded: RealDb,
) -> None:
    rule = await service.add_person_rule(OWNER, HOUSEHOLD_ID, OWNER_ID, "No pork")
    allergen = await service.add_allergen(OWNER, HOUSEHOLD_ID, OWNER_ID, "peanut", None)
    dislike = await service.add_dislike(OWNER, HOUSEHOLD_ID, OWNER_ID, "Olives")
    # Someone else's id cannot reach this person's rows.
    with pytest.raises(ApiError, match="already gone"):
        await service.remove_person_row(
            OWNER, "rules", HOUSEHOLD_ID, MEMBER_ID, str(rule["id"])
        )
    rows: tuple[tuple[PersonRowKind, dict[str, Any]], ...] = (
        ("rules", rule), ("allergens", allergen), ("dislikes", dislike),
    )  # fmt: skip
    for kind, row in rows:
        await service.remove_person_row(
            OWNER, kind, HOUSEHOLD_ID, OWNER_ID, str(row["id"])
        )
    for table in ("person_rules", "member_allergens", "member_dislikes"):
        assert seeded.scalar(f"select count(*) from public.{table}") == 0  # noqa: S608
    with pytest.raises(ApiError, match="already gone"):
        await service.remove_person_row(
            OWNER, "rules", HOUSEHOLD_ID, OWNER_ID, str(rule["id"])
        )
