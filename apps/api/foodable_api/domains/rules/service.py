"""Reading and adding the household's rules (``domain/rules.ts``,
``mcp/tools/rules.ts``).

Each add trims its text, refuses an empty one, and lands after the list's last
entry; an allergen or dislike already listed is refused. Each add is its own write,
as on the TypeScript server, so a call that fails part-way keeps what it added
before. Who may add is the caller's business (``tools``, ``routes``).
"""

from typing import Any

from foodable_api.core.actor import Actor
from foodable_api.core.db import run
from foodable_api.core.errors import ApiError, Code
from foodable_api.core.ids import new_id
from foodable_api.core.js_text import js_trim
from foodable_api.domains.rules import repository
from foodable_api.domains.rules.schemas import (
    Added,
    AllergenOut,
    HouseholdRules,
    PersonRowKind,
    PersonRulesOut,
    RuleBody,
    StoreRuleOut,
)

NAMED_ALLERGENS = (
    "peanut",
    "tree_nut",
    "milk",
    "egg",
    "wheat",
    "soy",
    "fish",
    "shellfish",
    "sesame",
)
ALLERGEN_OTHER = "other"
NOTHING_TO_ADD = "Pass store_rules and/or person with at least one change."

_TABLES: dict[PersonRowKind, repository.PersonTable] = {
    "rules": "person_rules",
    "allergens": "member_allergens",
    "dislikes": "member_dislikes",
}


def refused(text: str) -> ApiError:
    """A ``RulesInputError``: what the person typed is not a rule."""
    return ApiError(Code.invalid_input, text)


def _next_sort_order(rows: list[dict[str, Any]]) -> int:
    return max((int(r["sort_order"] or 0) for r in rows), default=-1) + 1


# ---- adding


async def add_store_rule(
    actor: Actor, household_id: str, store_id: str, body: str
) -> dict[str, Any]:
    text = js_trim(body)
    if not text:
        raise refused("Enter a store rule.")
    async with run(actor) as tx:
        existing = await repository.list_store_rules(tx, store_id)
    async with run(actor) as tx:
        return await repository.insert_store_rule(
            tx,
            {
                "id": new_id(),
                "household_id": household_id,
                "store_id": store_id,
                "body": text,
                "sort_order": _next_sort_order(existing),
            },
        )


async def add_person_rule(
    actor: Actor, household_id: str, user_id: str, body: str
) -> dict[str, Any]:
    text = js_trim(body)
    if not text:
        raise refused("Enter a person rule.")
    async with run(actor) as tx:
        existing = await repository.list_person_rules(tx, household_id, user_id)
    async with run(actor) as tx:
        return await repository.insert_person_rule(
            tx,
            {
                "id": new_id(),
                "household_id": household_id,
                "user_id": user_id,
                "body": text,
                "sort_order": _next_sort_order(existing),
            },
        )


async def add_allergen(
    actor: Actor,
    household_id: str,
    user_id: str,
    allergen: str,
    other_label: str | None,
) -> dict[str, Any]:
    if allergen not in NAMED_ALLERGENS and allergen != ALLERGEN_OTHER:
        raise refused("Unknown allergen.")
    label = js_trim(other_label or "") if allergen == ALLERGEN_OTHER else None
    if allergen == ALLERGEN_OTHER and not label:
        raise refused("Enter the other allergen.")
    async with run(actor) as tx:
        existing = await repository.list_allergens(tx, household_id, user_id)
    if any(_allergen_code(r["allergen"]) == allergen for r in existing):
        raise refused("That allergen is already listed.")
    async with run(actor) as tx:
        return await repository.insert_allergen(
            tx,
            {
                "id": new_id(),
                "household_id": household_id,
                "user_id": user_id,
                "allergen": allergen,
                "other_label": label,
            },
        )


async def add_dislike(
    actor: Actor, household_id: str, user_id: str, display_name: str
) -> dict[str, Any]:
    name = js_trim(display_name)
    if not name:
        raise refused("Enter a food they dislike.")
    async with run(actor) as tx:
        existing = await repository.list_dislikes(tx, household_id, user_id)
    if any(str(r["display_name"]).lower() == name.lower() for r in existing):
        raise refused("That dislike is already listed.")
    async with run(actor) as tx:
        return await repository.insert_dislike(
            tx,
            {
                "id": new_id(),
                "household_id": household_id,
                "user_id": user_id,
                "display_name": name,
            },
        )


async def remove_person_row(
    actor: Actor, kind: PersonRowKind, household_id: str, user_id: str, row_id: str
) -> None:
    """Removes one of a person's rules, allergens or dislikes; refused when it is
    not theirs, so a stale page reads as an error rather than a no-op."""
    async with run(actor) as tx:
        removed = await repository.delete_person_row(
            tx, _TABLES[kind], household_id, user_id, row_id
        )
    if not removed:
        raise ApiError(Code.not_found, "That entry is already gone.")


async def store_in_household(actor: Actor, household_id: str, store_id: str) -> bool:
    async with run(actor) as tx:
        return await repository.store_in_household(tx, household_id, store_id)


async def member_in_household(actor: Actor, household_id: str, user_id: str) -> bool:
    async with run(actor) as tx:
        return await repository.member_in_household(tx, household_id, user_id)


# ---- reading


def _allergen_code(raw: object) -> str:
    text = str(raw)
    return text if text in NAMED_ALLERGENS or text == ALLERGEN_OTHER else "other"


def _other_label(raw: object) -> str | None:
    return js_trim(raw) or None if isinstance(raw, str) else None


async def household_rules(actor: Actor, household_id: str) -> HouseholdRules:
    """Every store's rules, in store order, and each member's, by name."""
    async with run(actor) as tx:
        stores = await repository.list_stores(tx, household_id)
        members = await repository.list_members(tx, household_id)
        store_rules = [
            StoreRuleOut(
                store_id=str(store["id"]),
                store_name=str(store["name"]),
                id=str(rule["id"]),
                body=str(rule["body"]),
            )
            for store in stores
            for rule in await repository.list_store_rules(tx, str(store["id"]))
        ]
        person: list[PersonRulesOut] = []
        for member in members:
            user_id = str(member["user_id"])
            rules = await repository.list_person_rules(tx, household_id, user_id)
            allergens = await repository.list_allergens(tx, household_id, user_id)
            dislikes = await repository.list_dislikes(tx, household_id, user_id)
            person.append(
                PersonRulesOut(
                    user_id=user_id,
                    display_name=str(member["display_name"]),
                    rules=[
                        RuleBody(id=str(r["id"]), body=str(r["body"])) for r in rules
                    ],
                    allergens=[
                        AllergenOut.model_validate(
                            {
                                "allergen": _allergen_code(a["allergen"]),
                                "other_label": _other_label(a["other_label"]),
                            }
                        )
                        for a in allergens
                    ],
                    dislikes=[str(d["display_name"]) for d in dislikes],
                )
            )
    return HouseholdRules(store_rules=store_rules, person=person)


def rules_text(rules: HouseholdRules) -> str:
    store_text = (
        "\n".join(
            f"{r.store_name}: {r.body} [store_id: {r.store_id}]"
            for r in rules.store_rules
        )
        or "No store rules."
    )
    lines: list[str] = []
    for row in rules.person:
        allergens = ", ".join(
            f"{a.allergen} ({a.other_label})" if a.other_label else a.allergen
            for a in row.allergens
        )
        bits = [
            row.display_name,
            f"rules: {'; '.join(r.body for r in row.rules)}"
            if row.rules
            else "no rules",
            f"allergens: {allergens}" if row.allergens else "no allergens",
            f"dislikes: {', '.join(row.dislikes)}" if row.dislikes else "no dislikes",
        ]
        lines.append(" — ".join(bits) + f" [user_id: {row.user_id}]")
    person_text = "\n".join(lines) or "No members."
    return f"{store_text}\n\n{person_text}"


def added_text(added: Added) -> str:
    bits = [
        f"{n} {what}(s)"
        for n, what in (
            (added.store_rules, "store rule"),
            (added.person_rules, "person rule"),
            (added.allergens, "allergen"),
            (added.dislikes, "dislike"),
        )
        if n
    ]
    return f"Stored {', '.join(bits)}." if bits else "No rules added."
