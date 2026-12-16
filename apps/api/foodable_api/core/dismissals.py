"""Notice dismissals: which notices the household has dismissed, and their clean-up.

A port of ``apps/server/src/domain/notice-dismissals.ts`` and
``db/notice-dismissals.ts``. One ``notice_dismissals`` row per dismissed notice, named
by its key: the notice code, what it is about (``subject_kind``, ``subject_id``) and a
``related_key`` (the larger id of a food pair, or the scope a dismissal is tied to).

The write paths that delete a food, a fridge location or a recipe drop the dismissals
on it in the same transaction (the ``cleanup_*`` functions). A guarded agent delete
records those rows first (``capture_dismissals``), so its undo brings them back with
the thing they were dismissed on.

Which codes may be dismissed, which are food pairs and which carry a scope is the
notices registry's to say (``copy/notices.ts``); it arrives with the notices domain and
passes those facts in here (``lookup_dismissal_key`` takes ``pair``).
"""

from collections.abc import Callable, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Literal

from foodable_api.core import request_reads
from foodable_api.core.actor import Actor
from foodable_api.core.db import Tx
from foodable_api.core.ids import new_id

if TYPE_CHECKING:
    from foodable_api.core.guard import SnapshotRecorder

type SubjectKind = Literal[
    "food", "recipe", "recipe_ingredient", "fridge_item", "grocery_line", "member"
]

_COLUMNS = (
    "id, household_id, code, subject_kind, subject_id, related_key, dismissed_by, "
    "created_at"
)


@dataclass(frozen=True, slots=True)
class DismissalKey:
    code: str
    subject_kind: str
    subject_id: str
    related_key: str = ""


@dataclass(frozen=True, slots=True)
class Dismissal:
    id: str
    household_id: str
    code: str
    subject_kind: str
    subject_id: str
    related_key: str
    dismissed_by: str | None
    created_at: str

    @property
    def key(self) -> DismissalKey:
        return DismissalKey(
            self.code, self.subject_kind, self.subject_id, self.related_key
        )


def key_string(key: DismissalKey) -> str:
    """``dismissalKeyString``: one comparable string per key."""
    return f"{key.code}|{key.subject_kind}|{key.subject_id}|{key.related_key}"


def normalize_pair_ids(id_a: str, id_b: str) -> tuple[str, str]:
    """A pair as ``(subject_id, related_key)``: the smaller id first."""
    if id_a == id_b:
        return id_a, ""
    if id_a < id_b:
        return id_a, id_b
    return id_b, id_a


def lookup_dismissal_key(
    code: str,
    subject_kind: str,
    subject_id: str,
    related_id: str | None = None,
    *,
    pair: bool = False,
) -> DismissalKey:
    """The key a dismissal is stored under (``lookupDismissalKey``). ``pair`` says the
    code is dismissed per pair of foods (the notices registry's ``dismissPair``)."""
    if pair and related_id:
        subject, related = normalize_pair_ids(subject_id, related_id)
        return DismissalKey(code, subject_kind, subject, related)
    return DismissalKey(code, subject_kind, subject_id, related_id or "")


def dismissed_key_set(dismissals: Sequence[Dismissal]) -> set[str]:
    return {key_string(d.key) for d in dismissals}


def _from_row(row: dict[str, Any]) -> Dismissal:
    return Dismissal(
        id=str(row["id"]),
        household_id=str(row["household_id"]),
        code=str(row["code"]),
        subject_kind=str(row["subject_kind"]),
        subject_id=str(row["subject_id"]),
        related_key=str(row.get("related_key") or ""),
        dismissed_by=None
        if row.get("dismissed_by") is None
        else str(row["dismissed_by"]),
        created_at=str(row["created_at"]),
    )


async def list_for_household(tx: Tx, household_id: str) -> list[Dismissal]:
    """Newest first."""
    found = await tx.rows(
        f"select {_COLUMNS} from public.notice_dismissals "  # noqa: S608 - fixed text
        "where household_id = %s order by created_at desc",
        (household_id,),
    )
    return [_from_row(row) for row in found]


async def list_for_household_once(
    actor: Actor, tx: Tx, household_id: str
) -> list[Dismissal]:
    """``list_for_household``, read once for a person inside ``request_reads``."""
    return await request_reads.once_list(
        actor,
        household_id,
        request_reads.DISMISSALS,
        lambda: list_for_household(tx, household_id),
    )


async def insert(
    tx: Tx,
    household_id: str,
    key: DismissalKey,
    dismissed_by: str | None,
    *,
    dismissal_id: str | None = None,
) -> Dismissal:
    """Dismisses; the row already there when the key was dismissed before."""
    inserted = await tx.maybe_one(
        "insert into public.notice_dismissals "  # noqa: S608 - fixed text
        "(id, household_id, code, subject_kind, subject_id, related_key, dismissed_by) "
        "values (%s::uuid, %s, %s, %s, %s::uuid, %s, %s) "
        "on conflict (household_id, code, subject_kind, subject_id, related_key) "
        f"do nothing returning {_COLUMNS}",
        (
            dismissal_id or new_id(),
            household_id,
            key.code,
            key.subject_kind,
            key.subject_id,
            key.related_key,
            dismissed_by,
        ),
        "dismiss notice",
    )
    if inserted is not None:
        return _from_row(inserted)
    existing = await tx.maybe_one(
        f"select {_COLUMNS} from public.notice_dismissals "  # noqa: S608 - fixed text
        "where household_id = %s and code = %s and subject_kind = %s "
        "and subject_id = %s::uuid and related_key = %s",
        (household_id, key.code, key.subject_kind, key.subject_id, key.related_key),
        "get notice dismissal",
    )
    if existing is None:
        raise RuntimeError("Failed to dismiss notice: insert conflict but row missing")
    return _from_row(existing)


async def delete(tx: Tx, household_id: str, key: DismissalKey) -> bool:
    gone = await tx.rows(
        "delete from public.notice_dismissals where household_id = %s and code = %s "
        "and subject_kind = %s and subject_id = %s::uuid and related_key = %s "
        "returning id",
        (household_id, key.code, key.subject_kind, key.subject_id, key.related_key),
    )
    return len(gone) > 0


async def delete_by_id(tx: Tx, household_id: str, dismissal_id: str) -> bool:
    gone = await tx.rows(
        "delete from public.notice_dismissals "
        "where household_id = %s and id = %s::uuid returning id",
        (household_id, dismissal_id),
    )
    return len(gone) > 0


async def cleanup_for_subject(
    tx: Tx, household_id: str, subject_kind: str, subject_id: str
) -> None:
    await tx.execute(
        "delete from public.notice_dismissals where household_id = %s "
        "and subject_kind = %s and subject_id = %s::uuid",
        (household_id, subject_kind, subject_id),
    )


async def cleanup_for_related_key(tx: Tx, household_id: str, related_key: str) -> None:
    if not related_key:
        return
    await tx.execute(
        "delete from public.notice_dismissals "
        "where household_id = %s and related_key = %s",
        (household_id, related_key),
    )


async def cleanup_for_food(tx: Tx, household_id: str, food_id: str) -> None:
    await cleanup_for_subject(tx, household_id, "food", food_id)
    await cleanup_for_related_key(tx, household_id, food_id)


async def cleanup_for_fridge_location(
    tx: Tx, household_id: str, location_id: str
) -> None:
    await tx.execute(
        "delete from public.notice_dismissals where household_id = %s "
        "and subject_kind = 'fridge_item' and subject_id in ("
        "select id from public.fridge_items "
        "where household_id = %s and location_id = %s::uuid)",
        (household_id, household_id, location_id),
    )


async def cleanup_for_recipe(tx: Tx, household_id: str, recipe_id: str) -> None:
    await tx.execute(
        "delete from public.notice_dismissals where household_id = %s "
        "and subject_kind = 'recipe_ingredient' and subject_id in ("
        "select id from public.recipe_ingredients "
        "where household_id = %s and recipe_id = %s::uuid)",
        (household_id, household_id, recipe_id),
    )
    await cleanup_for_subject(tx, household_id, "recipe", recipe_id)


def dismissed_on(
    subject_kind: str, subject_ids: Sequence[str]
) -> Callable[[Dismissal], bool]:
    """Dismissals on one subject (what ``cleanup_for_subject`` drops)."""
    ids = set(subject_ids)
    return lambda d: d.subject_kind == subject_kind and d.subject_id in ids


async def capture_dismissals(
    rec: SnapshotRecorder,
    household_id: str,
    matches: Callable[[Dismissal], bool],
) -> int:
    """Records, before a delete clears them, the dismissals ``matches`` selects
    (``captureDismissals``), so undo brings them back. Returns how many."""
    found = await list_for_household(rec.tx, household_id)
    return await rec.capture_by_ids(
        "notice_dismissals", [d.id for d in found if matches(d)], "deleted"
    )
