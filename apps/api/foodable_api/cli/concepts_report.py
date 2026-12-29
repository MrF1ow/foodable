"""``python -m foodable_api.cli concepts-report``: what matching foods to their
ingredients (the taxonomy ``off_concepts``) would do to each household, read and never
written.

The report opens one transaction the database itself holds read-only
(``set transaction read only``), so a statement that tried to write would be refused
by Postgres, not by this code. It prints, for each household (a part of its own when
there is more than one), one section per count, each with up to ``SHOWN`` examples:
the foods whose name gives one ingredient, several, or none; the pairs of foods that
would merge (both foods' calories and whose numbers win) and, apart, the pairs that
would be skipped with the reason; and the fallback each plain food has. The foods that
have no numbers are all listed by name, since each is filled in from this list.

It asks the api's own code for every answer: the match of a name
(``concept_matches``, which ``assign_concept`` takes its one entry from), the pick of a
fallback (``decide_fallbacks``, the decision of ``refresh_fallback`` before it writes,
over the pure ``pick_fallback``), the plan of merges (``plan_concept_merges``) and the
foods ``strict-macros`` would refuse (``foods_without_numbers``). ``collect`` reads
and decides; ``format_household`` only prints.

A food or recipe name is free text, so every name is cleaned (``clean``) of control
characters before it is printed: a name must not move the cursor, recolour the terminal
or turn a line around.
"""

import re
import unicodedata
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field

from foodable_api.core.actor import SystemActor
from foodable_api.core.db import run
from foodable_api.core.js_number import number_to_string
from foodable_api.domains.foods import service
from foodable_api.domains.foods.repository import FoodsStore
from foodable_api.domains.foods.service import Food

USAGE = "Usage: python -m foodable_api.cli concepts-report"

# How long the pool waits for a first connection before the database counts as
# unreachable.
CONNECT_TIMEOUT_S = 10

# What a name that is only control or direction characters prints as.
NO_NAME = "(no readable name)"

# The examples each section prints; its count is always the whole.
SHOWN = 50


class ReportError(Exception):
    """The database is not in a state the report means anything in; the message is
    the reason, printed as ``concepts-report: <reason>``."""


_ANSI = re.compile(
    r"\x1b\[[0-?]*[ -/]*[@-~]"  # a CSI sequence
    r"|\x9b[0-?]*[ -/]*[@-~]"  # the same, as the single C1 character
    r"|\x1b\][^\x07\x1b]*(?:\x07|\x1b\\)?"  # an OS command, up to its end
    r"|\x1b[@-Z\\-_]"  # any other escape pair
)
_BLANKS = re.compile(" +")
# Control, format (direction marks and overrides, joiners), surrogate, and the
# line and paragraph separators.
_STRIPPED = frozenset({"Cc", "Cf", "Cs", "Zl", "Zp"})


def clean(text: str) -> str:
    """``text`` as it is printed: escape sequences, then every control, format
    (direction override and isolate included), surrogate, line and paragraph
    separator character taken out, and the whitespace that is left folded to one space.
    A tab or a line break between two words leaves a space, not a joined word. A name
    that is nothing else prints as ``NO_NAME``, never as a blank."""
    text = _ANSI.sub("", text)
    kept = [
        " " if ch.isspace() else ch
        for ch in text
        if ch.isspace() or unicodedata.category(ch) not in _STRIPPED
    ]
    return _BLANKS.sub(" ", "".join(kept)).strip() or NO_NAME


@dataclass(frozen=True, slots=True)
class NameLine:
    """A food and the ingredients its name folds to (one, several or none)."""

    name: str
    concepts: tuple[str, ...]
    by_hand: bool = False


@dataclass(frozen=True, slots=True)
class FallbackLine:
    """A plain food, its ingredient and the fallback it has (``pick_fallback``)."""

    name: str
    concept: str | None
    kind: str  # "product", "off", "own" or "none"
    detail: str


@dataclass(frozen=True, slots=True)
class MergeLine:
    keep: str
    drop: str
    concept: str
    keep_calories: float | None
    drop_calories: float | None
    numbers_from: str
    reason: str | None


@dataclass(slots=True)
class Part:
    """What one household's report says, decided and not yet printed."""

    household_id: str
    one: list[NameLine] = field(default_factory=lambda: [])
    several: list[NameLine] = field(default_factory=lambda: [])
    none: list[NameLine] = field(default_factory=lambda: [])
    merges: list[MergeLine] = field(default_factory=lambda: [])
    skipped: list[MergeLine] = field(default_factory=lambda: [])
    fallbacks: dict[str, list[FallbackLine]] = field(default_factory=lambda: {})
    without_numbers: list[str] = field(default_factory=lambda: [])
    changed_fallbacks: int = 0


def _sorted_by_name[T](items: Sequence[T], name: Callable[[T], str]) -> list[T]:
    return sorted(items, key=lambda item: (name(item).casefold(), name(item)))


async def check_ready(store: FoodsStore) -> None:
    """Refuses, with the reason, a database the report would say nothing true of:
    no ingredients loaded, the first match of foods to them not run yet, or an import
    that is still rewriting the copy (the ingredients of its rows are not all there).
    The state row is the sync's own, read here as the system."""
    # Imported here: the sync imports the foods service, which imports it back lazily.
    from foodable_api.core import off_sync

    if not await store.has_concepts():
        raise ReportError("the ingredient list (off_concepts) is empty")
    progress = await store.copy_progress()
    if progress is None or not progress[0]:
        raise ReportError("foods are not matched to their ingredients yet")
    kept = progress[1]
    if kept < off_sync.KEPT_VERSION:
        raise ReportError(
            "a full import is still rewriting the Open Food Facts copy "
            f"(version {kept}, this release keeps {off_sync.KEPT_VERSION})"
        )


async def _names(store: FoodsStore, plains: Sequence[Food], part: Part) -> None:
    """Sorts the plain foods by what the match of their name gives. An ingredient a
    person chose stays that one: the match does not touch it."""
    cache: dict[str, list[str]] = {}
    for food in plains:
        if food.concept_source == "person" and food.concept is not None:
            part.one.append(NameLine(food.name, (food.concept,), by_hand=True))
            continue
        key = service.plural_free_food_key(food.name)
        if key not in cache:
            cache[key] = await service.concept_matches(store, food.name)
        found = tuple(cache[key])
        line = NameLine(food.name, found)
        (
            part.none if not found else part.one if len(found) == 1 else part.several
        ).append(line)


def _merge_line(merge: service.ConceptMerge) -> MergeLine:
    return MergeLine(
        merge.keep.name,
        merge.drop.name,
        merge.concept,
        merge.keep.calories,
        merge.drop.calories,
        merge.numbers_from,
        merge.reason,
    )


def _fallback_line(
    food: Food, pick: service.Fallback, by_id: dict[str, Food]
) -> FallbackLine:
    if pick.product_id is not None:
        product = by_id.get(pick.product_id)
        what = service.food_display_name(product) if product else pick.product_id
        return FallbackLine(food.name, food.concept, "product", what)
    if pick.off_code is not None:
        named = (pick.off or {}).get("product_name")
        label = named if isinstance(named, str) and named else "unnamed"
        return FallbackLine(food.name, food.concept, "off", f"{pick.off_code} {label}")
    if service.has_custom_numbers(food):
        return FallbackLine(food.name, food.concept, "own", "its own numbers")
    why = (
        "no ingredient"
        if food.concept is None
        else "no product of its ingredient qualifies"
    )
    return FallbackLine(food.name, food.concept, "none", why)


async def collect_household(store: FoodsStore, household_id: str) -> Part:
    """Reads one household and decides every count; writes nothing, takes no lock."""
    part = Part(household_id)
    listed = [
        f for f in await service.list_foods(store, household_id) if not f.archived_at
    ]
    plains = _sorted_by_name(
        [f for f in listed if service.concept_eligible(f)], lambda f: f.name
    )
    await _names(store, plains, part)
    for merge in await service.plan_concept_merges(store, household_id):
        (part.skipped if merge.reason else part.merges).append(_merge_line(merge))
    by_id = {f.id: f for f in listed}
    picks = await service.decide_fallbacks(store, household_id, listed, search_off=True)
    for food, pick in _sorted_by_name(picks, lambda pair: pair[0].name):
        line = _fallback_line(food, pick, by_id)
        part.fallbacks.setdefault(line.kind, []).append(line)
        if (pick.product_id, pick.off_code, pick.off) != (
            food.fallback_product_id,
            food.fallback_off_code,
            food.fallback_document,
        ):
            part.changed_fallbacks += 1
    part.without_numbers = [
        f.name for f in await service.foods_without_numbers(store, household_id)
    ]
    return part


async def collect() -> list[Part]:
    """Every household's part, in one transaction that Postgres holds read-only."""
    async with run(SystemActor()) as tx:
        await tx.execute("set transaction read only")
        store = FoodsStore(tx)
        await check_ready(store)
        households = await tx.rows(
            "select id::text as id from public.households order by created_at, id"
        )
        return [await collect_household(store, str(h["id"])) for h in households]


# ---------------------------------------------------------------------------
# Printing


def _section(
    title: str, total: int, lines: Sequence[str], *, every: bool = False
) -> str:
    """A heading with the true count and, under it, up to ``SHOWN`` of its lines (all
    of them with ``every``)."""
    shown = list(lines) if every else list(lines[:SHOWN])
    note = "" if every or total <= len(shown) else f" (first {len(shown)} shown)"
    body = "".join(f"\n  {line}" for line in shown)
    return f"{title}: {total}{note}{body}"


def _calories(value: float | None) -> str:
    return "no calories" if value is None else f"{number_to_string(value)} kcal"


def _merge_text(line: MergeLine) -> str:
    keep, drop = clean(line.keep), clean(line.drop)
    pair = (
        f"{keep} ({_calories(line.keep_calories)}) <- "
        f"{drop} ({_calories(line.drop_calories)}), {clean(line.concept)}"
    )
    if line.reason is not None:
        return f"{pair}: {clean(line.reason)}"
    winner = "the dropped food's" if line.numbers_from == "drop" else "the kept food's"
    return f"{pair}; numbers: {winner}"


def format_household(part: Part) -> str:
    """One household's sections, as plain text."""
    names = [
        f"{clean(n.name)} -> {', '.join(clean(c) for c in n.concepts) or 'none'}"
        + (" (set by hand)" if n.by_hand else "")
        for n in (*part.one, *part.several, *part.none)
    ]
    one, several = len(part.one), len(part.several)
    sections = [
        _section("Names that give one ingredient", one, names[:one]),
        _section(
            "Names that give several ingredients",
            several,
            names[one : one + several],
        ),
        _section(
            "Names that give no ingredient", len(part.none), names[one + several :]
        ),
        _section(
            "Pairs that would merge",
            len(part.merges),
            [_merge_text(m) for m in part.merges],
        ),
        _section(
            "Pairs that would be skipped",
            len(part.skipped),
            [_merge_text(m) for m in part.skipped],
        ),
    ]
    for kind, title in (
        ("product", "Fallback: a product of the food"),
        ("off", "Fallback: an Open Food Facts product"),
        ("own", "Fallback: not needed, the food has its own numbers"),
        ("none", "Fallback: none"),
    ):
        found = part.fallbacks.get(kind, [])
        sections.append(
            _section(
                title,
                len(found),
                [
                    f"{clean(f.name)} [{clean(f.concept or 'no ingredient')}] -> "
                    f"{clean(f.detail)}"
                    for f in found
                ],
            )
        )
    sections.append(
        f"Fallbacks that differ from the stored ones: {part.changed_fallbacks}"
    )
    sections.append(
        _section(
            "Foods without numbers",
            len(part.without_numbers),
            [clean(n) for n in part.without_numbers],
            every=True,
        )
    )
    return "\n\n".join(sections)


def format_report(parts: Sequence[Part]) -> str:
    """The whole report: one part for a single household, a headed part for each when
    there are several."""
    if len(parts) == 1:
        return format_household(parts[0])
    return "\n\n".join(
        f"=== Household {clean(p.household_id)} ===\n\n{format_household(p)}"
        for p in parts
    )
