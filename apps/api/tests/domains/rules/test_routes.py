"""``/api/v1/rules``: the household's store rules and each member's rules."""

from typing import Any

import pytest

from foodable_api.core.actor import UserActor
from foodable_api.core.auth.site_sessions import create_session
from tests.core.conftest import (
    ADMIN_ID,
    HOUSEHOLD_ID,
    MEMBER_ID,
    OTHER_OWNER_ID,
    OWNER_ID,
    RealDb,
    auth_app,
    seed_household,
    served,
)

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


async def call(
    real: RealDb, user_id: str, method: str, path: str, body: Any = None
) -> Any:
    token = await create_session(user_id, None, None)
    async with served(auth_app(real), real) as client:
        client.cookies.set("nm_session", token)
        return await client.request(method, path, json=body)


async def call_raw(
    real: RealDb, user_id: str, method: str, path: str, body: str
) -> Any:
    """A request whose JSON body is written out: ``Infinity``, ``\\u0000`` and a lone
    surrogate's escape are JSON a client can send that ``json=`` cannot."""
    token = await create_session(user_id, None, None)
    async with served(auth_app(real), real) as client:
        client.cookies.set("nm_session", token)
        return await client.request(
            method, path, content=body, headers={"content-type": "application/json"}
        )


# ---- /api/v1/rules


async def test_the_household_s_rules_read_by_store_and_by_member(
    seeded: RealDb,
) -> None:
    base = f"/api/v1/rules/members/{MEMBER_ID}"
    await call(
        seeded,
        ADMIN_ID,
        "POST",
        f"/api/v1/rules/stores/{STORE_ID}/rules",
        {"body": " Bulk eggs "},
    )
    await call(seeded, MEMBER_ID, "POST", f"{base}/rules", {"body": "No late snacks"})
    await call(
        seeded,
        MEMBER_ID,
        "POST",
        f"{base}/allergens",
        {"allergen": "other", "other_label": " Kiwi "},
    )
    await call(seeded, MEMBER_ID, "POST", f"{base}/dislikes", {"display_name": "Olives"})  # fmt: skip
    res = await call(seeded, MEMBER_ID, "GET", "/api/v1/rules")
    assert res.status_code == 200
    body = res.json()
    assert [(r["store_name"], r["body"]) for r in body["store_rules"]] == [
        ("Costco", "Bulk eggs")
    ]
    people = {p["display_name"]: p for p in body["person"]}
    assert list(people) == ["Ada", "Max", "Olive"]
    assert [r["body"] for r in people["Max"]["rules"]] == ["No late snacks"]
    assert people["Max"]["allergens"] == [{"allergen": "other", "other_label": "Kiwi"}]
    assert people["Max"]["dislikes"] == ["Olives"]


async def test_store_rules_are_the_managers(seeded: RealDb) -> None:
    path = f"/api/v1/rules/stores/{STORE_ID}/rules"
    member = await call(seeded, MEMBER_ID, "POST", path, {"body": "Mine"})
    assert member.status_code == 403
    assert (
        member.json()["detail"] == "Only the household owner or an admin can do that."
    )
    unknown = await call(
        seeded, ADMIN_ID, "POST", f"/api/v1/rules/stores/{OTHER_STORE_ID}/rules", {"body": "x"}
    )  # fmt: skip
    assert unknown.status_code == 404
    assert unknown.json()["detail"] == "Unknown store."
    blank = await call(seeded, OWNER_ID, "POST", path, {"body": "   "})
    assert blank.status_code == 422
    assert blank.json()["detail"] == "Enter a store rule."


async def test_a_person_s_rules_are_their_own_unless_a_manager_edits_them(
    seeded: RealDb,
) -> None:
    mine = await call(
        seeded, MEMBER_ID, "POST", f"/api/v1/rules/members/{OWNER_ID}/rules", {"body": "x"}
    )  # fmt: skip
    assert mine.status_code == 403
    assert mine.json()["detail"] == "You can only edit your own rules."
    managed = await call(
        seeded, ADMIN_ID, "POST", f"/api/v1/rules/members/{MEMBER_ID}/rules", {"body": "y"}
    )  # fmt: skip
    assert managed.status_code == 201
    outside = await call(
        seeded, OWNER_ID, "POST", f"/api/v1/rules/members/{OTHER_OWNER_ID}/rules", {"body": "z"}
    )  # fmt: skip
    assert outside.status_code == 404
    assert outside.json()["detail"] == "That person is not in this household."


async def test_an_allergen_or_dislike_already_listed_is_refused(seeded: RealDb) -> None:
    base = f"/api/v1/rules/members/{OWNER_ID}"
    await call(seeded, OWNER_ID, "POST", f"{base}/allergens", {"allergen": "milk"})
    again = await call(
        seeded, OWNER_ID, "POST", f"{base}/allergens", {"allergen": "milk"}
    )
    assert (again.status_code, again.json()["detail"]) == (
        422,
        "That allergen is already listed.",
    )
    no_label = await call(
        seeded, OWNER_ID, "POST", f"{base}/allergens", {"allergen": "other"}
    )
    assert no_label.json()["detail"] == "Enter the other allergen."
    await call(
        seeded, OWNER_ID, "POST", f"{base}/dislikes", {"display_name": "Cilantro"}
    )
    twice = await call(
        seeded, OWNER_ID, "POST", f"{base}/dislikes", {"display_name": " cilantro"}
    )
    assert (twice.status_code, twice.json()["detail"]) == (
        422,
        "That dislike is already listed.",
    )


async def test_a_row_is_removed_once_and_only_from_its_person(seeded: RealDb) -> None:
    created = await call(
        seeded, OWNER_ID, "POST", f"/api/v1/rules/members/{OWNER_ID}/dislikes", {"display_name": "Figs"}
    )  # fmt: skip
    row_id = created.json()["id"]
    wrong = await call(
        seeded,
        ADMIN_ID,
        "DELETE",
        f"/api/v1/rules/members/{ADMIN_ID}/dislikes/{row_id}",
    )
    assert wrong.status_code == 404
    path = f"/api/v1/rules/members/{OWNER_ID}/dislikes/{row_id}"
    assert (await call(seeded, OWNER_ID, "DELETE", path)).status_code == 204
    gone = await call(seeded, OWNER_ID, "DELETE", path)
    assert (gone.status_code, gone.json()["detail"]) == (
        404,
        "That entry is already gone.",
    )


async def test_each_add_answers_with_the_row_it_wrote(seeded: RealDb) -> None:
    """I8: a write returns the written resource, as the store reads it back."""
    base = f"/api/v1/rules/members/{OWNER_ID}"
    store = await call(
        seeded, OWNER_ID, "POST", f"/api/v1/rules/stores/{STORE_ID}/rules", {"body": " Bags "}
    )  # fmt: skip
    rule = await call(seeded, OWNER_ID, "POST", f"{base}/rules", {"body": "No soda"})
    allergen = await call(
        seeded, OWNER_ID, "POST", f"{base}/allergens",
        {"allergen": "other", "other_label": " Kiwi "},
    )  # fmt: skip
    dislike = await call(
        seeded, OWNER_ID, "POST", f"{base}/dislikes", {"display_name": "Figs"}
    )
    assert [r.status_code for r in (store, rule, allergen, dislike)] == [201] * 4
    assert {k: v for k, v in store.json().items() if k != "id"} == {
        "household_id": HOUSEHOLD_ID,
        "store_id": STORE_ID,
        "body": "Bags",
        "sort_order": 0,
    }
    assert {k: v for k, v in rule.json().items() if k != "id"} == {
        "household_id": HOUSEHOLD_ID,
        "user_id": OWNER_ID,
        "body": "No soda",
        "sort_order": 0,
    }
    assert {k: v for k, v in allergen.json().items() if k != "id"} == {
        "household_id": HOUSEHOLD_ID,
        "user_id": OWNER_ID,
        "allergen": "other",
        "other_label": "Kiwi",
    }
    assert {k: v for k, v in dislike.json().items() if k != "id"} == {
        "household_id": HOUSEHOLD_ID,
        "user_id": OWNER_ID,
        "display_name": "Figs",
    }
    assert (
        seeded.scalar(
            "select count(*) from public.store_rules where id = %s",
            (store.json()["id"],),
        )
        == 1
    )


# ---- text Postgres cannot hold


@pytest.mark.parametrize(
    ("path", "body"),
    [
        ("rules", '{"body": "no\\u0000nuts"}'),
        ("dislikes", '{"display_name": "fi\\u0000gs"}'),
        ("allergens", '{"allergen": "other", "other_label": "x\\u0000"}'),
    ],
)
async def test_a_nul_in_a_rule_is_invalid_input_not_a_500(
    seeded: RealDb, path: str, body: str
) -> None:
    res = await call_raw(
        seeded, OWNER_ID, "POST", f"/api/v1/rules/members/{OWNER_ID}/{path}", body
    )
    assert res.status_code == 422, res.text
    assert res.json()["code"] == "invalid_input"


async def test_a_person_s_rules_allergens_and_dislikes_read_in_the_order_added(
    seeded: RealDb,
) -> None:
    # Not alphabetical, so a list sorted by its text (or reversed) reads otherwise.
    base = f"/api/v1/rules/members/{OWNER_ID}"
    for body in ["Rule C", "Rule A", "Rule B"]:
        await call(seeded, OWNER_ID, "POST", f"{base}/rules", {"body": body})
    for allergen in ["milk", "peanut", "egg"]:
        await call(
            seeded, OWNER_ID, "POST", f"{base}/allergens", {"allergen": allergen}
        )
    for name in ["Zucchini", "Apples", "Mango"]:
        await call(seeded, OWNER_ID, "POST", f"{base}/dislikes", {"display_name": name})
    res = await call(seeded, OWNER_ID, "GET", "/api/v1/rules")
    owner = next(p for p in res.json()["person"] if p["user_id"] == OWNER_ID)
    assert [r["body"] for r in owner["rules"]] == ["Rule C", "Rule A", "Rule B"]
    assert [a["allergen"] for a in owner["allergens"]] == ["milk", "peanut", "egg"]
    assert owner["dislikes"] == ["Zucchini", "Apples", "Mango"]
