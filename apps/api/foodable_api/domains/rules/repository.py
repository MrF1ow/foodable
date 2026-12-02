"""SQL for the rules tables, run as the caller (row level security applies)."""

from typing import Any, Literal

from psycopg import sql

from foodable_api.core.db import Tx, failing_as

type Row = dict[str, Any]
type PersonTable = Literal["person_rules", "member_allergens", "member_dislikes"]

# How ``deleteRef`` names each table in an error (``remove <label>``).
_LABELS: dict[PersonTable, str] = {
    "person_rules": "person rule",
    "member_allergens": "allergen",
    "member_dislikes": "dislike",
}


async def list_stores(tx: Tx, household_id: str) -> list[Row]:
    with failing_as("list grocery stores"):
        return await tx.rows(
            "select id, name from public.grocery_stores where household_id = %s "
            "order by sort_order asc, name asc",
            (household_id,),
        )


async def list_members(tx: Tx, household_id: str) -> list[Row]:
    with failing_as("list household members"):
        return await tx.rows(
            "select user_id, display_name from public.household_members "
            "where household_id = %s order by display_name asc",
            (household_id,),
        )


async def store_in_household(tx: Tx, household_id: str, store_id: str) -> bool:
    with failing_as("load grocery store"):
        found = await tx.rows(
            "select 1 from public.grocery_stores where id = %s and household_id = %s",
            (store_id, household_id),
        )
        return bool(found)


async def list_store_rules(tx: Tx, store_id: str) -> list[Row]:
    with failing_as("list store rules"):
        return await tx.rows(
            "select id, household_id, store_id, body, sort_order "
            "from public.store_rules where store_id = %s order by sort_order asc",
            (store_id,),
        )


async def list_person_rules(tx: Tx, household_id: str, user_id: str) -> list[Row]:
    with failing_as("list person rules"):
        return await tx.rows(
            "select id, household_id, user_id, body, sort_order "
            "from public.person_rules where household_id = %s and user_id = %s "
            "order by sort_order asc",
            (household_id, user_id),
        )


async def list_allergens(tx: Tx, household_id: str, user_id: str) -> list[Row]:
    with failing_as("list allergens"):
        return await tx.rows(
            "select id, household_id, user_id, allergen, other_label "
            "from public.member_allergens where household_id = %s and user_id = %s "
            "order by created_at asc",
            (household_id, user_id),
        )


async def list_dislikes(tx: Tx, household_id: str, user_id: str) -> list[Row]:
    with failing_as("list dislikes"):
        return await tx.rows(
            "select id, household_id, user_id, display_name "
            "from public.member_dislikes where household_id = %s and user_id = %s "
            "order by created_at asc",
            (household_id, user_id),
        )


async def insert_store_rule(tx: Tx, row: Row) -> Row:
    with failing_as("add store rule"):
        return await tx.one(
            "insert into public.store_rules "
            "(id, household_id, store_id, body, sort_order) "
            "values (%s, %s, %s, %s, %s) "
            "returning id, household_id, store_id, body, sort_order",
            (
                row["id"],
                row["household_id"],
                row["store_id"],
                row["body"],
                row["sort_order"],
            ),
            "add store rule",
        )


async def insert_person_rule(tx: Tx, row: Row) -> Row:
    with failing_as("add person rule"):
        return await tx.one(
            "insert into public.person_rules "
            "(id, household_id, user_id, body, sort_order) "
            "values (%s, %s, %s, %s, %s) "
            "returning id, household_id, user_id, body, sort_order",
            (
                row["id"],
                row["household_id"],
                row["user_id"],
                row["body"],
                row["sort_order"],
            ),
            "add person rule",
        )


async def insert_allergen(tx: Tx, row: Row) -> Row:
    with failing_as("add allergen"):
        return await tx.one(
            "insert into public.member_allergens "
            "(id, household_id, user_id, allergen, other_label) "
            "values (%s, %s, %s, %s, %s) "
            "returning id, household_id, user_id, allergen, other_label",
            (
                row["id"],
                row["household_id"],
                row["user_id"],
                row["allergen"],
                row["other_label"],
            ),
            "add allergen",
        )


async def insert_dislike(tx: Tx, row: Row) -> Row:
    with failing_as("add dislike"):
        return await tx.one(
            "insert into public.member_dislikes "
            "(id, household_id, user_id, display_name) "
            "values (%s, %s, %s, %s) "
            "returning id, household_id, user_id, display_name",
            (row["id"], row["household_id"], row["user_id"], row["display_name"]),
            "add dislike",
        )


async def delete_person_row(
    tx: Tx, table: PersonTable, household_id: str, user_id: str, row_id: str
) -> bool:
    """Removes one of a person's rows; an id that is someone else's matches nothing."""
    with failing_as(f"remove {_LABELS[table]}"):
        gone = await tx.rows(
            sql.SQL(
                "delete from public.{} where id = %s and household_id = %s "
                "and user_id = %s returning id"
            ).format(sql.Identifier(table)),
            (row_id, household_id, user_id),
        )
    return bool(gone)


async def member_in_household(tx: Tx, household_id: str, user_id: str) -> bool:
    with failing_as("load household membership"):
        found = await tx.rows(
            "select 1 from public.household_members where user_id = %s "
            "and household_id = %s",
            (user_id, household_id),
        )
        return bool(found)
