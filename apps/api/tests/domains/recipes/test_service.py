"""recipes/service.py, each part held to TypeScript's (bun-differential where noted).

- Macros (``macrosForPerson``): per-100 g foods count by grams, per-100 ml foods by
  millilitres, and a small cup or spoon share of a high-yield recipe still counts (the
  share is exact; only the totals round). Worked examples, then generated recipes.
- Step mentions (``findMissingMentions``): a food a step names that the recipe does
  not list is a warning, with its excerpt, offsets, amount and message. A worked
  example, then every input TypeScript's own mention tests give the function.
- Sharing: a shared recipe document is read as TypeScript reads it (every refusal in
  its words), and a pasted link is turned into the one address that gets fetched, or
  refused before any network.
- Use-soon ideas (``recipesUsingExpiring``): only recipes the kitchen can make now,
  complete macros first, then the ones that use more of the expiring foods, then by
  name.
- Twin databases: a sequence TypeScript runs alone and the same sequence split
  between the servers leave the same rows (a recipe, its ingredients, a person's
  version, a portion, a plan entry and a draft), and a draft expires 7 days after it
  was made on either server."""

from __future__ import annotations

import ast
import asyncio
import dataclasses
import json
import random
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator
from dataclasses import dataclass
from pathlib import Path
from typing import Any, cast

import psycopg
import pytest

from foodable_api.core import safe_fetch
from foodable_api.core.js_number import number_to_string
from foodable_api.domains.foods.repository import FoodsStore
from foodable_api.domains.foods.service import EffectiveFood, Food, normalize_food_name
from foodable_api.domains.kitchen.service import Item
from foodable_api.domains.recipes import service
from foodable_api.domains.recipes.service import (
    Ingredient,
    PlanRule,
    Quantity,
    Recipe,
    RecipePlan,
    RuleShape,
)
from tests.core.conftest import (
    ADMIN_ID,
    HOUSEHOLD_ID,
    MEMBER_ID,
    OTHER_HOUSEHOLD_ID,
    OWNER_ID,
    RealDb,
    seed_household,
)
from tests.domains.kitchen.conftest import EGGS, FLOUR, MILK, ROLL, STORE
from tests.domains.recipes.conftest import (
    OWNER,
    Twins,
    api_step,
    plan_day,
    recipe_rows,
    today,
    ts_steps,
)
from tests.support.bun_eval import SERVER_DIR, bun_eval
from tests.support.fake_net import FakeNet, response
from tests.support.ingredient_corpus import CORPUS
from tests.support.mention_inputs import CASES as INPUTS
from tests.support.recipe_caption_corpus import CAPTIONS
from tests.support.ts_server import run_ts, user_actor

# --- Macros -------------------------------------------------------------------

H = "h"


def _macro_food(food_id: str, **over: Any) -> Food:
    return Food(
        id=food_id,
        household_id=H,
        kind="food",
        name=food_id,
        normalized_name=normalize_food_name(food_id),
        **over,
    )


def _line(food_id: str, amount: float, unit: str, n: int = 0) -> Ingredient:
    return Ingredient(
        id=f"i{n}",
        household_id=H,
        recipe_id="r",
        display_name=food_id,
        quantity=Quantity(amount, unit),
        food_id=food_id,
        sort_order=n,
        note=None,
    )


OIL = _macro_food(
    "oil",
    nutrition_basis="100g",
    grams_per_ml=0.92,
    calories=884,
    protein_g=0,
    carbs_g=0,
    fat_g=100,
)
JUICE = _macro_food(
    "juice",
    nutrition_basis="100ml",
    grams_per_ml=1.04,
    calories=45,
    protein_g=0.7,
    carbs_g=10.4,
    fat_g=0.2,
)


def test_a_teaspoon_share_of_a_twelve_portion_recipe_still_counts() -> None:
    # 1 tsp of oil over 12 portions; the expected values are TypeScript's
    # (``macrosForPerson`` run in bun on the same input).
    macros = service.macros_for_person([_line("oil", 1, "tsp")], 12, 1, {"oil": OIL})
    assert macros["calories"] == 3.5
    assert macros["fat_g"] == 0.4
    assert macros["incomplete"] is False


def test_a_per_100_ml_food_counts_by_millilitres_not_grams() -> None:
    # 1 cup is 240 ml: 108 kcal by millilitres (45 per 100 ml); by its 249.6 g it
    # would be 112.3.
    macros = service.macros_for_person(
        [_line("juice", 1, "cup")], 1, 1, {"juice": JUICE}
    )
    assert macros["calories"] == 108
    assert macros["carbs_g"] == 25


def test_an_ingredient_with_a_gap_makes_the_sum_incomplete() -> None:
    bare = _macro_food("bare")
    macros = service.macros_for_person(
        [_line("juice", 250, "ml"), _line("bare", 10, "g", 1)],
        1,
        1,
        {"juice": JUICE, "bare": bare},
    )
    assert macros["incomplete"] is True
    assert macros["calories"] == 112.5


_TS_MACROS = """
const r = await import(server + "/src/domain/recipes.ts");
return input.map((c) => {
    const foods = new Map(c.foods.map((f) => [f.id, {
        id: f.id, householdId: "h", kind: "food", name: f.id, normalizedName: f.id,
        defaultUnit: "g", gramsPerEach: f.gpe, gramsPerMl: f.gpm,
        nutritionBasis: f.basis, calories: f.kcal, proteinG: f.p, carbsG: f.c,
        fatG: f.f, fiberG: f.fib, sugarG: null, alcoholG: null,
    }]));
    const ingredients = c.lines.map((l, n) => ({
        id: "i" + n, householdId: "h", recipeId: "r", kind: "food",
        displayName: l.food, quantity: { amount: l.amount, unit: l.unit },
        foodId: l.food, sortOrder: n, note: null,
    }));
    return r.macrosForPerson(ingredients, c.yield, c.portions, foods);
});
"""

UNITS = [
    "g",
    "kg",
    "ml",
    "l",
    "cup",
    "tbsp",
    "tsp",
    "each",
    "oz",
    "lb",
    "fl oz",
    "pinch",
]


def _cases(seed: int, count: int) -> list[dict[str, Any]]:
    rng = random.Random(seed)  # noqa: S311 - a repeatable sequence, not a secret

    def maybe(value: float) -> float | None:
        return None if rng.random() < 0.15 else value

    cases: list[dict[str, Any]] = []
    for _ in range(count):
        foods = [
            {
                "id": f"f{n}",
                "gpe": maybe(round(rng.uniform(5, 300), 1)),
                "gpm": maybe(round(rng.uniform(0.5, 1.5), 3)),
                "basis": rng.choice(["100g", "100ml", None]),
                "kcal": maybe(round(rng.uniform(0, 900), 1)),
                "p": maybe(round(rng.uniform(0, 40), 1)),
                "c": maybe(round(rng.uniform(0, 90), 1)),
                "f": maybe(round(rng.uniform(0, 100), 1)),
                "fib": maybe(round(rng.uniform(0, 10), 1)),
            }
            for n in range(4)
        ]
        lines = [
            {
                "food": f"f{rng.randrange(4)}",
                "amount": rng.choice([0.25, 0.5, 1, 1.5, 2, 3, 100, 250, 0.125]),
                "unit": rng.choice(UNITS),
            }
            for _ in range(rng.randint(1, 5))
        ]
        cases.append(
            {
                "foods": foods,
                "lines": lines,
                "yield": rng.choice([1, 2, 4, 6, 12, 24]),
                "portions": rng.choice([0.5, 1, 1.5, 2, 3]),
            }
        )
    return cases


def _api_macros(case: dict[str, Any]) -> dict[str, Any]:
    catalog = {
        f["id"]: _macro_food(
            f["id"],
            grams_per_each=f["gpe"],
            grams_per_ml=f["gpm"],
            nutrition_basis=f["basis"],
            calories=f["kcal"],
            protein_g=f["p"],
            carbs_g=f["c"],
            fat_g=f["f"],
            fiber_g=f["fib"],
        )
        for f in case["foods"]
    }
    lines = [
        _line(line["food"], line["amount"], line["unit"], n)
        for n, line in enumerate(case["lines"])
    ]
    return service.macros_for_person(lines, case["yield"], case["portions"], catalog)


@pytest.mark.parametrize("seed", [3, 17])
def test_macros_are_typescripts_on_generated_recipes(seed: int) -> None:
    cases = _cases(seed, 800)
    by_ts = bun_eval(_TS_MACROS, cases)
    differ = [
        (c, ts, api)
        for c, ts in zip(cases, by_ts, strict=True)
        if (api := _api_macros(c)) != ts
    ]
    assert differ == [], differ[:3]
    # The generated set holds complete sums with cup and spoon shares, and
    # per-100 ml foods.
    assert sum(not m["incomplete"] for m in by_ts) > 100


# --- Step mentions ------------------------------------------------------------

_TS_MENTIONS = """
const m = await import(server + "/src/domain/recipe-mentions.ts");
return input.map((c) => m.findMissingMentions(c));
"""


def _api_mentions(case: dict[str, Any]) -> list[dict[str, Any]]:
    ingredients = [
        service.MentionIngredient(
            name=x["name"],
            food_name=x.get("foodName"),
            food_id=x.get("foodId"),
            generic_food_id=x.get("genericFoodId"),
            generic_food_name=x.get("genericFoodName"),
        )
        for x in case["ingredients"]
    ]
    given: list[dict[str, Any]] = case.get("vocabulary") or []
    vocabulary = [(str(v["name"]), v.get("foodId")) for v in given]
    found = service.find_missing_mentions(
        case.get("instructions"), ingredients, vocabulary, case.get("dismissed") or ()
    )
    out: list[dict[str, Any]] = []
    for w in found:
        wire: dict[str, Any] = {"food": w.food, "key": w.key}
        if w.food_id is not None:
            wire["foodId"] = w.food_id
        wire.update(
            excerpt=w.excerpt,
            stepIndex=w.step_index,
            start=w.start,
            end=w.end,
            excerptStart=w.excerpt_start,
            excerptEnd=w.excerpt_end,
            amount=w.amount,
            note=w.note,
            message=w.message,
        )
        out.append(wire)
    return out


def test_an_unlisted_egg_in_a_step_is_a_warning() -> None:
    (warning,) = _api_mentions(
        {
            "instructions": "Whisk 2 eggs with the milk.\nFry in butter.",
            "ingredients": [{"name": "milk"}, {"name": "butter"}],
        }
    )
    assert (warning["key"], warning["stepIndex"], warning["amount"]) == ("egg", 0, 2)
    assert warning["excerpt"] == "Whisk 2 eggs with the milk."


def test_a_listed_food_is_no_warning() -> None:
    assert (
        _api_mentions(
            {
                "instructions": "Whisk 2 eggs with the milk.",
                "ingredients": [{"name": "eggs"}, {"name": "milk"}],
            }
        )
        == []
    )


def test_every_typescript_mention_case_answers_alike() -> None:
    assert len(INPUTS) > 300
    by_ts = bun_eval(_TS_MENTIONS, INPUTS)
    differ = [
        (n, case, ts, api)
        for n, (case, ts) in enumerate(zip(INPUTS, by_ts, strict=True))
        if (api := _api_mentions(case)) != ts
    ]
    assert differ == [], differ[:3]
    assert sum(bool(ts) for ts in by_ts) > 100


# --- JS text semantics: steps, notes and sentence ends ------------------------

# Where Python's ``re`` and JS's regexes part: digits outside ASCII (fullwidth,
# Arabic-Indic), the long s that Python's IGNORECASE folds to "s", and the
# whitespace sets (JS's ``\\s`` takes U+FEFF and NBSPs, not U+001C or U+0085).
_ODD_SPACES = ["\x1c", "\x1f", "\x85", "\ufeff", "\u00a0", "\u202f", "\u3000"]
_SPACES = [*_ODD_SPACES, " ", "\t", "\n", "\r", "\v"]
_STEP_WORDS = ["Step 1", "step \u0663", "\u017ftep 2", "STEP 3:", "1.", "\uff11.",
               "\u0663.", "\uff12)", "2)", "-", "\u2022", "*", "Boil", "mix well",
               "to taste", "salt", ", to taste", "pinch"]  # fmt: skip

_TS_TEXT_SEMANTICS = """
const r = await import(server + "/src/domain/recipes.ts");
const n = await import(server + "/src/domain/not-measured.ts");
const m = await import(server + "/src/domain/recipe-mentions.ts");
return {
    steps: input.steps.map((s) => r.recipeSteps(s)),
    notes: input.notes.map((t) => [n.isNotMeasuredNote(t), r.measuredNote(t)]),
    mentions: input.mentions.map((c) => m.findMissingMentions(c)),
};
"""


def _text_semantics_cases() -> dict[str, list[Any]]:
    rng = random.Random(20261203)  # noqa: S311 - a repeatable corpus
    steps = [
        "".join(rng.choice(_SPACES + _STEP_WORDS) for _ in range(rng.randint(1, 8)))
        for _ in range(4000)
    ]
    notes: list[str] = []
    for _ in range(4000):
        gap = rng.choice(_SPACES)
        tail = rng.choice(
            ["to taste", "as needed", "a pinch", "TO TASTE", "to ta\u017fte"]
        )
        notes.append(
            rng.choice([*_SPACES, ""])
            + rng.choice(["salt", "", "chopped"])
            + rng.choice([",", ", ", "," + gap, " "])
            + tail.replace(" ", rng.choice([" ", gap]))
            + rng.choice([*_SPACES, ""])
        )
    mentions: list[dict[str, Any]] = []
    for _ in range(1500):
        a, b, c = (rng.choice(_SPACES) for _ in range(3))
        mentions.append(
            {
                "instructions": f"Melt the butter.{a}Pour in 2{b}% milk.{c}"
                f"Whisk 2{rng.choice(_SPACES)}eggs{rng.choice(['.', '!', ''])}"
                f"{rng.choice(_SPACES)}Serve.",
                "ingredients": [{"name": "butter"}],
                "vocabulary": [],
            }
        )
    return {"steps": steps, "notes": notes, "mentions": mentions}


def test_an_excerpt_around_emoji_is_clipped_in_utf16_units_as_typescript_clips_it() -> (
    None
):
    # A long sentence is clipped by length; JS counts an emoji as two units.
    long = (
        "Preheat the oven to 350 degrees {e} and line a baking sheet with parchment "
        "paper {e} while you prepare everything else for the recipe {e} carefully, "
        "then {e} whisk the onions until smooth and silky {e} before serving to "
        "guests who are waiting {e} at the table {e} now"
    )
    cases = [
        {"instructions": long.replace("{e}", e), "ingredients": [],
         "vocabulary": [{"name": "onions"}], "dismissed": []}
        for e in ("\U0001f373", "", "\U0001f373\U0001f373")
    ]  # fmt: skip
    want = bun_eval(
        'const m = await import(server + "/src/domain/recipe-mentions.ts");'
        " return input.map((c) => m.findMissingMentions(c));",
        cases,
    )
    assert [_api_mentions(c) for c in cases] == want
    assert all(len(w) == 1 for w in want)


def test_steps_notes_and_sentence_ends_read_text_as_typescripts_regexes_do() -> None:
    cases = _text_semantics_cases()
    ts = bun_eval(_TS_TEXT_SEMANTICS, cases)
    steps = [
        (s, want)
        for s, want in zip(cases["steps"], ts["steps"], strict=True)
        if service.recipe_steps(s) != want
    ]
    notes = [
        (t, want)
        for t, want in zip(cases["notes"], ts["notes"], strict=True)
        if [service.is_not_measured_note(t), service.measured_note(t)] != want
    ]
    mentions = [
        (c["instructions"], want)
        for c, want in zip(cases["mentions"], ts["mentions"], strict=True)
        if _api_mentions(c) != want
    ]
    assert (steps[:3], notes[:3], mentions[:3]) == ([], [], [])
    # The corpus reaches every branch: numbered and plain steps, both note
    # answers, and mentions with and without an amount.
    assert {len(x) for x in ts["steps"]} >= {0, 1, 2}
    assert {x[0] for x in ts["notes"]} == {True, False}
    assert None in {x[1] for x in ts["notes"]}
    amounts = {w["amount"] for found in ts["mentions"] for w in found}
    assert {None, 2} <= amounts


# --- Sharing ------------------------------------------------------------------

FOOD = {
    "calories": 1,
    "protein_g": None,
    "carbs_g": None,
    "fat_g": None,
    "fiber_g": None,
    "sugar_g": None,
    "saturated_fat_g": None,
    "alcohol_g": None,
    "caffeine_mg": None,
    "grams_per_ml": None,
    "grams_per_each": None,
}


def _doc(**over: Any) -> str:
    doc: dict[str, Any] = {
        "version": 1,
        "name": "Soup",
        "portions": 2,
        "instructions": None,
        "tags": [],
        "ingredients": [],
    }
    doc.update(over)
    return json.dumps(doc)


def _ing(**over: Any) -> dict[str, Any]:
    line: dict[str, Any] = {
        "food_name": "Rice",
        "amount": 100,
        "unit": "g",
        "food": dict(FOOD),
    }
    line.update(over)
    return line


DOCUMENTS = [
    "not json",
    "[]",
    "null",
    "{}",
    '{"version":2}',
    '{"version":"1"}',
    '{"version":true}',
    '{"version":1.0,"name":"x","portions":1,"instructions":null,"tags":[],'
    '"ingredients":[]}',
    '{"version":1,"name":"x","portions":NaN,"instructions":null,"tags":[],'
    '"ingredients":[]}',
    '{"version":1,"name":"x","portions":1e400,"instructions":null,"tags":[],'
    '"ingredients":[]}',
    _doc(),
    _doc(name="  "),
    _doc(name="a" * 201),
    _doc(name=5),
    _doc(portions=0),
    _doc(portions=-1),
    _doc(portions=1e8),
    _doc(portions="2"),
    _doc(instructions="a\u000bb"),
    _doc(instructions="a\tb\nc"),
    _doc(tags=["a"] * 21),
    _doc(tags=[""]),
    _doc(tags=["x" * 41]),
    _doc(tags="a"),
    _doc(tags=["a", 5]),
    _doc(ingredients=[_ing()]),
    _doc(ingredients=[_ing(amount=None)]),
    _doc(ingredients=[_ing(unit=None)]),
    _doc(ingredients=[_ing(amount=None, unit=None)]),
    _doc(ingredients=[_ing(food_name=" ")]),
    _doc(ingredients=[_ing(unit="x" * 17)]),
    _doc(ingredients=[5]),
    _doc(ingredients=[_ing(food={**FOOD, "calories": -1})]),
    _doc(ingredients=[_ing(food={**FOOD, "grams_per_ml": 0})]),
    _doc(ingredients=[_ing(food={**FOOD, "nutrition_basis": "x"})]),
    _doc(ingredients=[_ing(food={**FOOD, "nutrition_basis": "100ml"})]),
    _doc(ingredients=[_ing(food={k: v for k, v in FOOD.items() if k != "fat_g"})]),
    _doc(ingredients=[_ing(amount=0, unit=None)]),
    _doc(ingredients=[_ing(food=None)]),
    _doc(ingredients=[_ing()] * 201),
    json.dumps({"version": 1, "name": "Soup", "portions": 2, "ingredients": []}),
    _doc(extra=1, ingredients=[_ing(extra=2)]),
    _doc(name=" Soup  "),
    "﻿" + _doc(),
    _doc(name="\U0001f600" * 200),
    _doc(name="\U0001f600" * 101),
]

_TS_DOCUMENTS = """
const d = await import(server + "/src/domain/sharing-document.ts");
return input.map((text) => {
    try {
        return { ok: d.parseShareDocument(text) };
    } catch (e) {
        return { err: e.message };
    }
});
"""


def _api_document(text: str) -> dict[str, Any]:
    try:
        return {"ok": service.parse_share_document(text)}
    except service.ShareDocumentError as err:
        return {"err": str(err)}


def test_a_document_is_read_as_typescript_reads_it() -> None:
    by_ts = bun_eval(_TS_DOCUMENTS, DOCUMENTS)
    differ = [
        (text[:80], ts, api)
        for text, ts in zip(DOCUMENTS, by_ts, strict=True)
        if (api := _api_document(text)) != ts
    ]
    assert differ == [], differ[:3]
    assert sum("ok" in x for x in by_ts) >= 8


TOKEN = "A" * 43

LINKS = [
    "",
    "   ",
    f"https://food.example/s/{TOKEN}",
    f"https://food.example/s/{TOKEN}.json",
    f"  https://food.example:8443/s/{TOKEN}  ",
    f"http://food.example/s/{TOKEN}",
    f"https://127.0.0.1/s/{TOKEN}",
    f"https://localhost/s/{TOKEN}",
    f"https://user:pw@food.example/s/{TOKEN}",
    "https://food.example/s/short",
    f"https://food.example/recipes/{TOKEN}",
    f"https://food.example/s/{TOKEN}?x=1#y",
    "ftp://food.example/s/x",
    "food.example/s/x",
    "just some words",
    '{"version":1}',
    "﻿" + '{"version":1}',
]

_TS_LINKS = """
const s = await import(server + "/src/domain/sharing-source.ts");
return input.map((raw) => {
    try {
        return { ok: s.parseSharedRecipeInput(raw) };
    } catch (e) {
        return { err: [e.code, e.message] };
    }
});
"""


def _api_link(raw: str) -> dict[str, Any]:
    try:
        kind, value = service.parse_shared_recipe_input(raw)
    except service.SharedRecipeImportError as err:
        return {"err": [err.code, err.message]}
    return {"ok": {"kind": kind, "url" if kind == "url" else "text": value}}


def test_a_pasted_link_becomes_the_address_typescript_fetches() -> None:
    by_ts = bun_eval(_TS_LINKS, LINKS)
    differ = [
        (raw, ts, api)
        for raw, ts in zip(LINKS, by_ts, strict=True)
        if (api := _api_link(raw)) != ts
    ]
    assert differ == [], differ[:3]
    assert {
        "ok": {"kind": "url", "url": f"https://food.example/s/{TOKEN}.json"}
    } in by_ts


# --- Use-soon ideas -----------------------------------------------------------


def _named_food(food_id: str, name: str, **over: object) -> Food:
    return Food(
        id=food_id,
        household_id=H,
        kind="food",
        name=name,
        normalized_name=normalize_food_name(name),
        **over,  # pyright: ignore[reportArgumentType]
    )


SPINACH = _named_food(
    "spinach", "Spinach", calories=23, protein_g=2.9, carbs_g=3.6, fat_g=0.4
)
EGG_FOOD = _named_food(
    "eggs",
    "Eggs",
    calories=143,
    protein_g=12.6,
    carbs_g=0.7,
    fat_g=9.5,
    grams_per_each=50,
)
MYSTERY = _named_food("mystery", "Mystery")
CATALOG = {f.id: EffectiveFood(f, None) for f in (SPINACH, EGG_FOOD, MYSTERY)}


def _recipe(recipe_id: str, name: str) -> Recipe:
    return Recipe(
        id=recipe_id,
        household_id=H,
        creator_id="u",
        name=name,
        yield_portions=1,
        instructions=None,
        source_url=None,
        tags=(),
        notes=None,
        prep_minutes=None,
        cook_minutes=None,
        verification="verified",
        draft_expires_at=None,
        updated_at=None,
    )


def _row(recipe: Recipe, *needs: tuple[str, float, str]) -> object:
    ingredients = [
        Ingredient(
            id=f"{recipe.id}-{n}",
            household_id=H,
            recipe_id=recipe.id,
            display_name=food_id,
            quantity=Quantity(amount, unit),
            food_id=food_id,
            sort_order=n,
            note=None,
        )
        for n, (food_id, amount, unit) in enumerate(needs)
    ]
    return service._SuggestionRow(  # pyright: ignore[reportPrivateUsage]
        recipe,
        ingredients,
        service.macros_for_person(ingredients, recipe.yield_portions, 1, CATALOG),
    )


def _item(item_id: str, food_id: str, amount: float, unit: str, expires: str) -> Item:
    return Item(
        id=item_id,
        household_id=H,
        location_id="fridge",
        kind="food",
        display_name=food_id.title(),
        amount=amount,
        unit=unit,
        food_id=food_id,
        expires_on=expires,
    )


def test_cookable_recipes_rank_complete_first_then_by_how_much_they_use() -> None:
    spinach = _item("i1", "spinach", 200, "g", "2026-12-04")
    eggs = _item("i2", "eggs", 6, "each", "2026-12-05")
    rows = [
        _row(
            _recipe("r1", "Zesty omelette"), ("eggs", 2, "each"), ("spinach", 50, "g")
        ),
        _row(_recipe("r2", "Boiled eggs"), ("eggs", 2, "each")),
        _row(_recipe("r3", "Mystery eggs"), ("eggs", 1, "each"), ("mystery", 1, "g")),
        # Needs more spinach than the kitchen holds: not cookable.
        _row(_recipe("r4", "Spinach soup"), ("spinach", 500, "g")),
    ]
    stock = [spinach, eggs, _item("i3", "mystery", 10, "g", "")]
    uses = service.recipes_using_expiring(
        rows,  # pyright: ignore[reportArgumentType]
        stock,
        [eggs, spinach],
        CATALOG,
    )
    # Soonest expiry first; the mystery recipe's macros are incomplete, so last.
    assert [u.item.id for u in uses] == ["i1", "i2"]
    assert [r.recipe.name for r in uses[0].recipes] == ["Zesty omelette"]
    assert [r.recipe.name for r in uses[1].recipes] == [
        "Zesty omelette",
        "Boiled eggs",
        "Mystery eggs",
    ]


def test_an_item_with_no_expiry_date_is_left_out() -> None:
    undated = _item("i1", "spinach", 200, "g", "")
    assert service.recipes_using_expiring([], [undated], [undated], CATALOG) == []


# --- Twin databases -----------------------------------------------------------


def _steps() -> list[dict[str, Any]]:
    return [
        {"op": "create", "name": "Omelette", "yield": 2, "tags": ["Breakfast"]},
        {"op": "add", "recipe": "Omelette", "food": EGGS, "amount": 3, "unit": "each"},
        {"op": "add", "recipe": "Omelette", "food": MILK, "amount": 100, "unit": "ml"},
        {"op": "portion", "recipe": "Omelette", "portions": 1.5},
        {
            "op": "variant",
            "recipe": "Omelette",
            "food": EGGS,
            "action": "amount",
            "amount": 4,
            "unit": "each",
        },
        {
            "op": "plan",
            "recipe": "Omelette",
            "date": plan_day(),
            "slot": "breakfast",
            "servings": 3,
            "today": today(),
        },
        {
            "op": "import",
            "name": "Pancakes",
            "yield": 4,
            "text": "Pancakes\n2 eggs\n250 ml milk",
            "lines": [
                {"name": "eggs", "amount": 2, "unit": "each", "food": EGGS},
                {"name": "milk", "amount": 250, "unit": "ml", "food": MILK},
            ],
        },
        # Refused alike: a plan entry already there is left as it is, a portion of
        # nothing is refused.
        {
            "op": "plan",
            "recipe": "Omelette",
            "date": plan_day(),
            "slot": "breakfast",
            "servings": 3,
            "today": today(),
        },
        {"op": "portion", "recipe": "Omelette", "portions": 0},
    ]


async def test_a_sequence_split_between_the_servers_leaves_typescripts_rows(
    twins: Twins, tmp_path: Path
) -> None:
    steps = _steps()
    alone = ts_steps((twins.ts_owner_url, twins.ts_app_url), tmp_path, steps)
    assert alone[:-1] == ["ok"] * (len(steps) - 1), alone
    mixed: list[str] = []
    for index, step in enumerate(steps):
        if index % 2:
            mixed.append(await api_step(step))
        else:
            mixed += ts_steps(
                (twins.mixed.owner_url, twins.mixed.app_url), tmp_path, [step]
            )
    assert mixed == alone
    ts_rows, api_rows = (
        recipe_rows(twins.ts_owner_url),
        recipe_rows(twins.mixed.owner_url),
    )
    assert api_rows == ts_rows
    # Each kind was written: the twin holds a recipe, a version, a draft, a plan
    # entry and a portion.
    assert {k: len(v) for k, v in api_rows.items()} == {
        "recipes": 2,
        "ingredients": 4,
        "portions": 1,
        "versions": 1,
        "plans": 1,
        "imports": 1,
    }


async def test_the_api_alone_writes_the_rows_typescript_writes_alone(
    twins: Twins, tmp_path: Path
) -> None:
    steps = _steps()
    alone = ts_steps((twins.ts_owner_url, twins.ts_app_url), tmp_path, steps)
    by_api = [await api_step(step) for step in steps]
    assert by_api == alone
    assert recipe_rows(twins.mixed.owner_url) == recipe_rows(twins.ts_owner_url)


async def test_a_draft_expires_7_days_after_it_was_made_on_either_server(
    twins: Twins, tmp_path: Path
) -> None:
    (draft,) = [s for s in _steps() if s["op"] == "import"]
    assert ts_steps((twins.ts_owner_url, twins.ts_app_url), tmp_path, [draft]) == ["ok"]
    assert await api_step(draft) == "ok"
    for url in (twins.ts_owner_url, twins.mixed.owner_url):
        (row,) = recipe_rows(url)["recipes"]
        assert (row[0], row[2], row[5]) == ("Pancakes", "unverified", 7), url


# --- Ingredient lines and recipe text -----------------------------------------

_TEXT_JS = """
const lines = await import(`${server}/src/domain/ingredient-lines.ts`);
const text = await import(`${server}/src/domain/recipe-text.ts`);
const num = (v) => v == null ? null : String(v);
const item = (x) => ({
    line: x.line, name: x.name, note: x.note, section: x.section,
    quantity: x.quantity ? [num(x.quantity.amount), x.quantity.unit] : null,
});
return input.map(([kind, value]) => {
    if (kind === "lines") {
        const out = lines.parseIngredientLines(value);
        return { items: out.items.map(item), unresolved: out.unresolved };
    }
    const out = text.parseRecipeText(value[0], value[1] == null ? {} : { fallbackName: value[1] });
    return {
        name: out.name, ingredients: out.ingredients.map(item), steps: out.steps,
        unresolved: out.unresolved, hasRecipe: out.hasRecipe,
        yieldPortions: num(out.yieldPortions),
    };
});
"""


def _item_py(x: service.ParsedIngredient) -> dict[str, Any]:
    return {
        "line": x.line,
        "name": x.name,
        "note": x.note,
        "section": x.section,
        "quantity": None
        if x.quantity is None
        else [number_to_string(x.quantity.amount), x.quantity.unit],
    }


def _text_py(kind: str, value: Any) -> Any:
    if kind == "lines":
        out = service.parse_ingredient_lines(value)
        return {"items": [_item_py(x) for x in out.items], "unresolved": out.unresolved}
    got = service.parse_recipe_text(value[0], value[1])
    return {
        "name": got.name,
        "ingredients": [_item_py(x) for x in got.ingredients],
        "steps": got.steps,
        "unresolved": got.unresolved,
        "hasRecipe": got.has_recipe,
        "yieldPortions": None
        if got.yield_portions is None
        else number_to_string(got.yield_portions),
    }


def _text_diffs(cases: list[tuple[str, Any]]) -> list[Any]:
    js = bun_eval(_TEXT_JS, cases)
    diffs: list[Any] = []
    for (kind, value), expected in zip(cases, js, strict=True):
        actual = _text_py(kind, value)
        if actual != expected:
            diffs.append({"in": value, "js": expected, "py": actual})
    return diffs


_HEADERS = ["Ingredients:", "INGREDIENTS 👇", "🛒 Shopping list", "You'll need:",
    "Method", "Directions:", "📝 Steps", "How to make it:", "Notes:", "Tips",
    "For the sauce:", "Make the dressing: 2 tbsp olive oil", "Storage:",
    "1️⃣ Mix everything", "Step 2: Bake for 20 minutes", "3) Serve hot",
    "Serves 4", "Makes about 12 cookies", "Prep time: 10 min", "Ready in 30 minutes",
    "I've made this 20 times!", "#dinner #easy @chef.amy", "✅ 2 cups rice",
    "• 1 onion, diced", "- salt to taste", "Super easy weeknight pasta 🍝",
    "This is the best thing I have ever cooked, honestly, you should try it.",
    "You\u2019ll need 2 eggs and 1 cup milk", "Note: keeps 3 days", "", "  "]  # fmt: skip


def _captions(seed: int, count: int) -> list[str]:
    rng = random.Random(seed)  # noqa: S311 - a repeatable corpus, not a secret
    out: list[str] = []
    for _ in range(count):
        lines = [
            rng.choice(_HEADERS) if rng.random() < 0.4 else rng.choice(CORPUS)
            for _ in range(rng.randint(1, 12))
        ]
        out.append(rng.choice(["\n", "\r\n", "\n\n"]).join(lines))
    return out


def test_ingredient_lines_parse_as_typescript_parses_them() -> None:
    rng = random.Random(3)  # noqa: S311 - a repeatable corpus, not a secret
    batches = [[line] for line in CORPUS]
    batches += [
        [f"{q} {w}"]
        for q in ("1", "2", "1 x")
        for w in ("small", "medium", "Large", "x eggs")
    ]
    batches += [
        rng.sample(CORPUS, rng.randint(2, 8)) + rng.sample(_HEADERS, 1)
        for _ in range(150)
    ]
    diffs = _text_diffs([("lines", batch) for batch in batches])
    assert diffs == [], json.dumps(diffs[:5], ensure_ascii=False)


def test_recipe_text_parses_as_typescript_parses_it() -> None:
    cases: list[tuple[str, Any]] = [("text", [c, None]) for c in CAPTIONS]
    cases += [("text", [c, "Fallback dish"]) for c in CAPTIONS[:10]]
    cases += [("text", [c, None]) for c in _captions(9, 400)]
    diffs = _text_diffs(cases)
    assert diffs == [], json.dumps(diffs[:3], ensure_ascii=False)


def test_dotted_and_dotless_i_headers_read_as_typescript_reads_them() -> None:
    # JS regexes with /i do not fold U+0130 or U+0131 to "i", so "\u0130nstructions"
    # is not a header in TypeScript; Python's re.I would fold them.
    tail = "\nMix the batter well\nBake it for ten minutes"
    captions = [
        "Pancakes\n\nIngredients\n2 cups flour\n1 egg\n\n\u0130nstructions" + tail,
        "Pancakes\n\nIngredients\n2 cups flour\n1 egg\n\nInstruct\u0131ons" + tail,
        "Pancakes\n\nIngred\u0131ents\nflour\negg\n\nMethod" + tail,
        "Pancakes\n\n\u0130NGREDIENTS\n2 cups flour\n1 egg\n\nSteps\nMix the batter",
        "Pancakes\nIngredients\n2 cups flour\nMethod\nMix it\nT\u0130ps\nkeeps well",
    ]
    diffs = _text_diffs([("text", [c, None]) for c in captions])
    assert diffs == [], json.dumps(diffs[:3], ensure_ascii=False)


def test_a_caption_reads_as_a_name_ingredients_and_steps() -> None:
    got = service.parse_recipe_text(
        "Garlic shrimp 🍤\nIngredients:\n• 1 lb shrimp\n• 3 cloves garlic, minced\n"
        "• salt to taste\nMethod\n1. Melt the butter\n2. Add shrimp\nServes 2\n#dinner"
    )
    assert got.name == "Garlic shrimp"
    assert [(i.name, i.quantity, i.note) for i in got.ingredients] == [
        ("shrimp", service.ParsedQuantity(1, "lb"), None),
        ("garlic", service.ParsedQuantity(3, "each"), "minced, cloves"),
        ("salt", None, "to taste"),
    ]
    assert got.steps == ["Melt the butter", "Add shrimp", "Serves 2"]
    assert got.yield_portions == 2


def test_the_caption_fixtures_parse_as_typescript_parses_them() -> None:
    folder = SERVER_DIR / "src/view/lib/fixtures/captions"
    captions = [p.read_text() for p in sorted(folder.glob("*.txt"))]
    assert captions
    diffs = _text_diffs([("text", [c, None]) for c in captions])
    assert diffs == [], json.dumps(diffs[:3], ensure_ascii=False)


# --- Links, JSON-LD, social readers, import messages --------------------------

_IMPORT_JS = """
const link = await import(`${server}/src/domain/recipe-link.ts`);
const ld = await import(`${server}/src/domain/recipe-jsonld.ts`);
const social = await import(`${server}/src/domain/social-readers.ts`);
const imp = await import(`${server}/src/domain/recipe-import.ts`);
const num = (v) => v == null ? null : String(v);
const run = (kind, v) => {
    switch (kind) {
        case "link": {
            const ok = link.validateRecipeLink(v);
            if (!ok.ok) return null;
            const s = link.recipeSource(ok.url);
            return [link.cleanRecipeLink(ok.url), s.kind, s.label, s.shortLink];
        }
        case "source": {
            const u = imp.safeSourceUrl(v);
            return u ? u.href : null;
        }
        case "ld": {
            const r = ld.readRecipeJsonLd(v);
            return r && [r.name, r.ingredients, r.instructions, num(r.yieldPortions),
                num(r.prepMinutes), num(r.cookMinutes)];
        }
        case "entities": return ld.decodeRecipeHtmlEntities(v);
        case "tiktok": {
            const r = social.parseTikTokPage(v);
            return r.ok ? [r.text, r.subtitleUrl] : r.reason;
        }
        case "vtt": return social.webVttToText(v);
        case "fb": {
            const r = social.parseFacebookOembed(v);
            return r.ok ? r.text : r.reason;
        }
        case "fbEndpoint": {
            const r = social.facebookOembedEndpoint(v);
            return r.ok ? r.endpoint : null;
        }
        case "message": {
            const o = { recipeId: null, recipeName: null, verification: null,
                unresolvedLines: [], readerFailure: null, fromMemory: false,
                rememberedUntil: null, source: null, problems: [], ...v };
            return [imp.importOutcomeMessage(o), imp.importOutcomeParts(o).reason ?? null];
        }
        case "prepare": {
            const p = imp.prepareImportedRecipe({ ...v, parsed: { items: v.items.map(
                (i) => ({ ...i, quantity: i.quantity && { amount: i.quantity[0], unit: i.quantity[1] } })),
                unresolved: [] } });
            return [p.name, num(p.yieldPortions), p.instructions, num(p.prepMinutes),
                num(p.cookMinutes), p.parsed.items.map((i) => [i.name, i.note]),
                p.parsed.unresolved];
        }
    }
};
return input.map(([kind, v]) => { try { return run(kind, v); } catch (e) { return `threw ${e}`; } });
"""


def _num_or_none(value: float | None) -> str | None:
    return None if value is None else number_to_string(value)


def _import_py(kind: str, v: Any) -> Any:
    if kind == "link":
        url = service.validate_recipe_link(v)
        if url is None:
            return None
        info = service.recipe_source(url)
        return [service.clean_recipe_link(url), info.kind, info.label, info.short_link]
    if kind == "source":
        found = service.safe_source_url(v)
        return None if found is None else found.href
    if kind == "ld":
        r = service.read_recipe_jsonld(v)
        return r and [
            r.name,
            r.ingredients,
            r.instructions,
            _num_or_none(r.yield_portions),
            _num_or_none(r.prep_minutes),
            _num_or_none(r.cook_minutes),
        ]
    if kind == "entities":
        return service.decode_recipe_html_entities(v)
    if kind == "tiktok":
        page = service.parse_tiktok_page(v)
        return (
            page.reason
            if isinstance(page, service.ReaderFailed)
            else [page.text, page.subtitle_url]
        )
    if kind == "vtt":
        return service.web_vtt_to_text(v)
    if kind == "fb":
        read = service.parse_facebook_oembed(v)
        return read.reason if isinstance(read, service.ReaderFailed) else read.text
    if kind == "fbEndpoint":
        return service.facebook_oembed_endpoint(v)
    if kind == "message":
        outcome = service.ImportOutcome(
            v["status"],
            recipe_name=v.get("recipeName"),
            problems=tuple(
                service.Problem(p["code"], p["message"], p.get("ingredientId"), None)
                for p in v.get("problems", [])
            ),
            source=None
            if v.get("source") is None
            else service.ImportSource(v["source"]["kind"], None, v["source"]["label"]),
            reader_failure=v.get("readerFailure"),
            from_memory=v.get("fromMemory", False),
        )
        return [
            service.import_outcome_message(outcome),
            service.import_outcome_parts(outcome)[1],
        ]
    prepared = service.prepare_imported_recipe(
        name=v["name"],
        fallback_name=v["fallbackName"],
        yield_portions=v["yieldPortions"],
        steps=v["steps"],
        prep_minutes=v["prepMinutes"],
        cook_minutes=v["cookMinutes"],
        parsed=service.ParsedIngredientLines(
            [
                service.ParsedIngredient(
                    i["line"],
                    i["name"],
                    None
                    if i["quantity"] is None
                    else service.ParsedQuantity(*i["quantity"]),
                    i["note"],
                    None,
                )
                for i in v["items"]
            ],
            [],
        ),
    )
    return [
        prepared.name,
        _num_or_none(prepared.yield_portions),
        prepared.instructions,
        _num_or_none(prepared.prep_minutes),
        _num_or_none(prepared.cook_minutes),
        [[i.name, i.note] for i in prepared.items],
        prepared.unresolved,
    ]


def _import_diffs(cases: list[tuple[str, Any]]) -> list[Any]:
    js = bun_eval(_IMPORT_JS, cases)
    diffs: list[Any] = []
    for (kind, value), expected in zip(cases, js, strict=True):
        try:
            actual = _import_py(kind, value)
        except Exception as err:
            actual = f"threw {err!r}"
        if actual != expected:
            diffs.append({"kind": kind, "in": value, "js": expected, "py": actual})
    return diffs


_LINK_HOSTS = ["example.com", "WWW.Example.COM", "www.allrecipes.com", "instagram.com",
    "www.instagram.com", "ig.me", "instagr.am", "m.facebook.com", "fb.watch", "fb.me",
    "threads.net", "www.tiktok.com", "vm.tiktok.com", "pinterest.co.uk", "pin.it",
    "uk.pinterest.com", "youtu.be", "music.youtube.com", "youtube.com.br", "localhost",
    "printer.local", "db.internal", "router.home.arpa", "intranet", "127.0.0.1",
    "10.0.0.5", "192.168.1.1", "169.254.169.254", "8.8.8.8", "[::1]", "[2001:4860::8888]",
    "0x7f.1", "2130706433", "example.com.", "a.b.c.example.org",
    "user:pw@example.com", "example.com:443", "example.com:8080", "example.com:80"]  # fmt: skip
_LINK_PATHS = ["", "/", "/recipe/", "/a/b/c", "/a//b/", "/%7Euser/", "/r/ü/", "/a/./b/../c/",
    "/p/PARITY1/", "/reel/123", "/watch?v=x", "/videos/9/"]  # fmt: skip
_LINK_QUERIES = ["", "?", "?utm_source=x&b=2&a=1", "?fbclid=1", "?q=a+b&q=c%20d",
    "?Z=1&a=2&_ga=3&ref=4&REF=5", "?x=%zz&y=%E2%82", "?é=ü&a", "?a=1&&b", "?si=1&t=2",
    "?igsh=abc&img_index=2"]  # fmt: skip
_LINK_PREFIXES = ["https://", "http://", "HTTPS://", "", "//", "ftp://", "javascript:",
    "  https://"]  # fmt: skip


def _links(seed: int, count: int) -> list[str]:
    rng = random.Random(seed)  # noqa: S311 - a repeatable corpus, not a secret
    return [
        rng.choice(_LINK_PREFIXES)
        + rng.choice(_LINK_HOSTS)
        + rng.choice(_LINK_PATHS)
        + rng.choice(_LINK_QUERIES)
        + rng.choice(["", "#frag", "#"])
        for _ in range(count)
    ]


def test_links_validate_and_clean_as_typescript_does() -> None:
    links = [*_links(21, 1500), "", "  ", "not a link", "example", "https://",
        "mailto:x@y.z", "example.com:8080/x", "http:8080",
        "https://instagram.com/p/X/?igsh=1"]  # fmt: skip
    cases = [(k, link) for link in links for k in ("link", "source")]
    # Only a cleaned https link reaches the Facebook reader.
    cases += [("fbEndpoint", link) for link in links if link.startswith("https://")]
    diffs = _import_diffs(cases)
    assert diffs == [], json.dumps(diffs[:5], ensure_ascii=False)


_IDN_HOSTS = [
    # IDN, mixed case and already-punycode
    "www.küchengötter.de", "рецепты.рф", "café.example", "CAFÉ.Example", "xn--caf-dma.com",
    "XN--CAF-DMA.com", "Xn--Caf-Dma.Example", "www.xn--kchengtter-jcb0e.de", "bücher.de.",
    "faß.de", "ΣΟΦΟΣ.gr", "日本語.jp", "例え。テスト", "\uff45\uff58\uff41\uff4d\uff50\uff4c\uff45.com", "%C3%BC.example",
    "münchen.local", "xn--mnchen-3ya.local", "%E2%82.example", "a\u00ad b.example",
    # emoji
    "☕.example", "🍋.example", "i❤️.ws", "xn--53h.example", "🥚🥚.example",
    # bidi, joiners and marks
    "مثال.إختبار", "עברית.example", "0a.\u05d0", "a\u200db.example", "\u0915\u094d\u200d.example",
    "\u0301a.example", "a\u200cb.example",
    # invalid punycode and other refusals
    "xn--.example", "xn--a.example", "xn--abc-.example", "xn--zz.example",
    "xn--ls8h.example", "xn--caf-dma\u00e9.example", "xn--xn--caf-dma-.example",
    "xn--55555577.example", "xn--a-ecp.ru", "-bad-.example", "ab--c.example",
    "a\ufffdb.example", "a\u2028b.example", "x" * 70 + ".example", "a..b.example",
    "xn--tda.example", "xn--ida.example", "xn---\u216b.example", "xn--xn---3ra.example",
    "XN--xn---Y\u2121.example", "xn--a-xn--tdaxn--a-xn--ls8h.example", "\U0001fa8d.example",
    # the SSRF checks run on the mapped host: fullwidth loopback, metadata and
    # private names and addresses stay refused
    "\uff4c\uff4f\uff43\uff41\uff4c\uff48\uff4f\uff53\uff54",
    "\uff11\uff12\uff17.\uff10.\uff10.\uff11", "169\u3002254\u3002169\u3002254",
    "metadata.google.\uff49\uff4e\uff54\uff45\uff52\uff4e\uff41\uff4c",
    "printer.\uff4c\uff4f\uff43\uff41\uff4c", "\uff11\uff10.0.0.5",
]  # fmt: skip


def test_an_idn_link_becomes_the_punycode_host_typescript_fetches() -> None:
    links = [f"https://{host}/rezepte/x" for host in _IDN_HOSTS]
    links += [f"{host}/soup" for host in _IDN_HOSTS[:8]]
    cases = [(k, link) for link in links for k in ("link", "source")]
    diffs = _import_diffs(cases)
    assert diffs == [], json.dumps(diffs[:5], ensure_ascii=False)
    refused = [
        "\uff4c\uff4f\uff43\uff41\uff4c\uff48\uff4f\uff53\uff54",
        "169\u3002254\u3002169\u3002254",
    ]
    assert all(service.validate_recipe_link(f"https://{h}/x") is None for h in refused)
    url = service.validate_recipe_link("https://www.küchengötter.de/rezepte/x")
    assert url is not None
    assert url.href == "https://www.xn--kchengtter-jcb0e.de/rezepte/x"
    assert service.recipe_link_key("https://www.example.com/a/?utm_x=1#f") == (
        "https://www.example.com/a"
    )


_LD_VALUES: list[Any] = [None, 0, 1, "", "x", True, [], {}, 4, 2.6, "4-6 servings",
    "Serves 8", ["4", "4 servings"], {"value": 3, "unitText": "people"}, {"value": "x"},
    "PT1H30M", "P1DT2H", "PT0M", "pt15m", "PT2.5M", "1e400", 1e300]  # fmt: skip
_LD_STRINGS = ["Soup &amp; Bread", "&amp;#39;quoted&amp;#39;", "<b>Bold</b> step",
    "1. Boil water\n2) Add pasta\nStep 3: Drain", "&#x1F600; &#128512; &#xD800; &#99999999;",
    "&frac12; cup &nbsp;milk", "&constructor; &Amp; &unknown;", "  spaced   out  "]  # fmt: skip


def _ld_doc(rng: random.Random) -> Any:
    def any_value() -> Any:
        return rng.choice([*_LD_VALUES, rng.choice(_LD_STRINGS)])

    step = lambda: rng.choice([  # noqa: E731
        rng.choice(_LD_STRINGS),
        {"@type": "HowToStep", "text": rng.choice(_LD_STRINGS)},
        {"@type": "HowToStep", "name": rng.choice(_LD_STRINGS)},
        {"@type": "ListItem", "item": {"text": rng.choice(_LD_STRINGS)}},
        {"@type": "HowToSection", "name": "Sauce",
         "itemListElement": [{"text": rng.choice(_LD_STRINGS)}, "3. Stir"]},
        {"@type": "ItemList", "itemListElement": [{"name": "Mix"}, "Bake"]},
        None, 5, [],
    ])  # fmt: skip
    recipe: dict[str, Any] = {
        "@type": rng.choice(
            [
                "Recipe",
                ["Recipe", "NewsArticle"],
                "http://schema.org/Recipe",
                "schema:recipe",
                "Article",
            ]
        ),
        "name": rng.choice([rng.choice(_LD_STRINGS), None, 3]),
        rng.choice(["recipeIngredient", "ingredients"]): rng.choice(
            [
                [rng.choice(CORPUS) for _ in range(rng.randint(0, 5))],
                rng.choice(CORPUS),
                [{"name": "2 eggs"}, None, 0, ["a", None]],
                None,
                "",
            ]
        ),
        "recipeInstructions": rng.choice(
            [
                [step() for _ in range(rng.randint(0, 4))],
                rng.choice(_LD_STRINGS),
                step(),
            ]
        ),
        "recipeYield": any_value(),
        "prepTime": any_value(),
        "cookTime": any_value(),
    }
    shape = rng.randrange(4)
    if shape == 0:
        return recipe
    if shape == 1:
        return {
            "@context": "https://schema.org",
            "@graph": [{"@type": "WebPage"}, recipe],
        }
    if shape == 2:
        return [{"@type": "Recipe", "name": "Empty"}, recipe]
    return {"1": {"x": recipe}, "a": {"@type": "Recipe", "name": "Keyed"}, "0": recipe}


def _ld_html(rng: random.Random) -> str:
    blocks: list[str] = []
    for _ in range(rng.randint(1, 3)):
        body = json.dumps(_ld_doc(rng), ensure_ascii=rng.random() < 0.5)
        body = rng.choice(
            [body, f"{body};", f"<!-- {body} -->", f"<!--{body}--!>", "{bad json"]
        )
        attrs = rng.choice(['type="application/ld+json"', "type='application/ld+json' id=x",
                            "TYPE = application/ld+json", 'type="text/javascript"'])  # fmt: skip
        blocks.append(f"<script {attrs}>{body}</script>")
    return "<html><head>" + "\n".join(blocks) + "</head></html>"


def _fixtures(folder: str) -> list[tuple[str, str]]:
    root = SERVER_DIR / "src/view/lib/fixtures" / folder
    return [(p.name, p.read_text()) for p in sorted(root.iterdir())]


def test_pages_read_their_recipe_as_typescript_reads_it() -> None:
    rng = random.Random(5)  # noqa: S311 - a repeatable corpus, not a secret
    pages = [text for _, text in _fixtures("recipe-pages")] + [
        _ld_html(rng) for _ in range(400)
    ]
    cases: list[tuple[str, Any]] = [("ld", page) for page in pages]
    cases += [("entities", s) for s in _LD_STRINGS]
    diffs = _import_diffs(cases)
    assert diffs == [], json.dumps(diffs[:3], ensure_ascii=False)


_VTT_LINES = ["WEBVTT", "", "1", "00:00:01.000 --> 00:00:02.000", "<c>2 cups</c> flour",
    "2 cups flour", "NOTE a note", "STYLE", "X-TIMESTAMP-MAP=LOCAL:0", "&amp; salt",
    "<<c>script>alert(1)<</c>/script>", "   ", "Mix well", "00:02.000 --> 00:03.000"]  # fmt: skip


def test_social_posts_read_as_typescript_reads_them() -> None:
    rng = random.Random(8)  # noqa: S311 - a repeatable corpus, not a secret
    cases: list[tuple[str, Any]] = []
    for name, text in _fixtures("social"):
        kind = (
            "vtt"
            if name.endswith(".vtt")
            else "fb"
            if name.endswith(".json")
            else "tiktok"
        )
        cases.append((kind, text))
    for _ in range(200):
        lines = [rng.choice(_VTT_LINES) for _ in range(rng.randint(1, 14))]
        cases.append(("vtt", rng.choice(["\n", "\r\n", "\n\n"]).join(lines)))
    for _ in range(150):
        struct: Any = {
            "desc": rng.choice([" Pasta\n2 cups flour ", "", None, 3]),
            "video": rng.choice(
                [
                    {
                        "subtitleInfos": [
                            {
                                "LanguageCodeName": rng.choice(
                                    ["fra-FR", "eng-US", "en", None]
                                ),
                                "Url": rng.choice(
                                    ["https://tiktokcdn.com/s.vtt", " ", 1]
                                ),
                            }
                        ]
                    },
                    {
                        "claInfo": {
                            "captionInfos": [
                                {"language": "en_US", "url": "https://x.tiktokv.com/c"}
                            ]
                        }
                    },
                    None,
                    "x",
                ]
            ),
        }
        data = {
            "__DEFAULT_SCOPE__": {
                "webapp.video-detail": {"itemInfo": {"itemStruct": struct}}
            }
        }
        body = rng.choice([json.dumps(data), "{", "null", "[]", '"s"'])
        cases.append(
            (
                "tiktok",
                f'<script id="__UNIVERSAL_DATA_FOR_REHYDRATION__" type="x">{body}</script>',
            )
        )
        p = rng.choice(
            ["<p>2 eggs<br>1 cup milk<br/><br/><br />Mix</p>", "<p></p>", ""]
        )
        title = rng.choice(['<a href="x">Pancakes &amp; more</a>', ""])
        html = (
            f'<blockquote class="x fb-xfbml-parse-ignore y">{title}{p}'
            f"<blockquote>inner</blockquote>{rng.choice(['Posted by <a>Amy</a> on Monday', ''])}"
            "</blockquote>"
        )
        cases.append(
            (
                "fb",
                json.dumps(
                    rng.choice([{"html": html}, {"html": " "}, [], {"html": 1}])
                ),
            )
        )
    diffs = _import_diffs(cases)
    assert diffs == [], json.dumps(diffs[:3], ensure_ascii=False)


def test_import_messages_and_clamps_are_typescript_s() -> None:
    rng = random.Random(13)  # noqa: S311 - a repeatable corpus, not a secret
    statuses = ["imported", "unverified_needs_review", "paste_needed", "no_recipe_in_text",
        "no_recipe_on_page", "robots_disallowed", "site_refused", "not_found", "timeout",
        "duplicate", "invalid_link"]  # fmt: skip
    codes = ["ingredient_no_food", "ingredient_no_amount", "unresolved_lines",
        "no_instructions", "no_name", "no_ingredients", "other"]  # fmt: skip
    cases: list[tuple[str, Any]] = []
    for _ in range(300):
        cases.append((
            "message",
            {
                "status": rng.choice(statuses),
                "recipeName": rng.choice([None, "Soup {site}", "Pasta"]),
                "problems": [
                    {"code": rng.choice(codes), "message": "m",
                     "ingredientId": rng.choice([None, "i1", "i2"])}
                    for _ in range(rng.randint(0, 3))
                ],
                "source": rng.choice([None, {"kind": "website", "label": "example.com"},
                                      {"kind": "tiktok", "label": "TikTok"}]),
                "readerFailure": rng.choice([None, "TikTok refused the request."]),
                "fromMemory": rng.random() < 0.3,
            },
        ))  # fmt: skip
    for _ in range(200):
        cases.append((
            "prepare",
            {
                "name": rng.choice([None, "", " 🍝 ", "Soup", "x" * 90, "a" * 78 + "😀😀", "  Bread  "]),
                "fallbackName": rng.choice(["example.com", "TikTok recipe"]),
                "yieldPortions": rng.choice([None, 0, 0.5, 1, 2.5, 1000, 1000.4, 1e9]),
                "steps": rng.sample([" Mix ", "", "Bake", "x" * 30], rng.randint(0, 4)),
                "prepMinutes": rng.choice([None, -1, 0, 15.5, 10_080, 10_081]),
                "cookMinutes": rng.choice([None, 30]),
                "items": [
                    {"line": f"l{i}", "name": rng.choice([" eggs ", "", "🥚", "y" * 130]),
                     "quantity": rng.choice([None, [2, "each"], [0, "g"], [-1, "g"]]),
                     "note": rng.choice([None, "n" * 600, "minced"])}
                    for i in range(rng.randint(0, 3))
                ],
            },
        ))  # fmt: skip
    diffs = _import_diffs(cases)
    assert diffs == [], json.dumps(diffs[:3], ensure_ascii=False)


# --- Importing a link on either server ----------------------------------------

_SOUP_PAGE = (
    '<script type="application/ld+json">'
    + json.dumps(
        {
            "@context": "https://schema.org",
            "@graph": [
                {"@type": "WebPage"},
                {
                    "@type": "Recipe",
                    "name": "Tomato &amp; Egg Soup",
                    "recipeYield": "4 servings",
                    "prepTime": "PT10M",
                    "recipeIngredient": [
                        "2 eggs",
                        "250 ml milk",
                        "salt to taste",
                        "200g flour 100g sugar",
                    ],
                    "recipeInstructions": [{"@type": "HowToStep", "text": "1. Whisk"}],
                },
            ],
        }
    )
    + "</script>"
)
_TIKTOK = "https://www.tiktok.com/@chef/video/123"
_PAGES: dict[str, Any] = {
    "https://soup.example/recipe": {"ok": True, "body": _SOUP_PAGE},
    "https://refuses.example/r": {
        "ok": False,
        "reason": "site_refused",
        "status": 403,
        "host": "cdn.refuses.example",
    },
    "https://gone.example/r": {"ok": False, "reason": "not_found", "status": 404},
    "https://gone.example/forever": {"ok": False, "reason": "not_found", "status": 410},
    _TIKTOK: {"ok": True, "body": None},  # the TikTok fixture, filled in below
}
# Each step: a url import's input, and whether to go through it again on the next.
_IMPORTS: list[dict[str, Any]] = [
    {"url": "https://soup.example/recipe/?utm_source=x#top"},
    {"url": "soup.example/recipe"},  # a duplicate
    {"url": "https://refuses.example/r"},
    {"url": "https://refuses.example/r"},  # remembered
    {"url": "https://gone.example/r"},
    {"url": "https://gone.example/r"},  # remembered
    {"url": "https://gone.example/forever"},
    {
        "url": "https://www.instagram.com/p/ABC/",
        "text": "Fried rice\n2 eggs\n1 cup rice",
    },
    {"url": _TIKTOK},
    {
        "url": "https://refuses.example/r",
        "retry": True,
        "text": "Toast\n2 slices bread",
    },
    {"url": "https://www.instagram.com/p/NOPE/"},
    {"url": "not a link"},
]

_TS_IMPORT = """
const I = await import(src + "/domain/recipe-import.ts");
const { liveRecipesStore } = await import(src + "/db/recipes.ts");
const { liveFoodsStore } = await import(src + "/db/foods.ts");
const { createPostgresFetchMemoryStore } = await import(src + "/db/fetch-memory.ts");
const { liveSocialReaderStatusStore } = await import(src + "/db/social-readers.ts");
const { run } = await import(src + "/db/sql.ts");
const fetcher = {
    robotsAllows: async () => true,
    fetchPage: async (url) => {
        const page = input.pages[url];
        if (!page) return { ok: false, reason: "not_found", status: 404, detail: "" };
        return page.ok
            ? { ok: true, url, status: 200, contentType: "text/html", body: page.body }
            : { ok: false, detail: "", host: null, ...page };
    },
};
const out = [];
for (const step of input.steps) {
    const o = await I.importRecipeFromUrl({
        recipes: liveRecipesStore(), foods: liveFoodsStore(), fetcher,
        memory: createPostgresFetchMemoryStore(),
        transaction: (fn) => run(async () => fn()),
        readers: { tiktok: true, facebook: false },
        readerStatus: liveSocialReaderStatusStore(),
    }, { householdId: input.householdId, creatorId: input.userId, textOrigin: "pasted",
         ...step, retry: step.retry === true });
    out.push([o.status, o.recipeName, o.verification, o.fromMemory,
        o.rememberedUntil === null, o.source && [o.source.kind, o.source.url, o.source.label],
        o.readerFailure, o.unresolvedLines, o.problems.map((p) => p.code),
        I.importOutcomeMessage(o)]);
}
return out;
"""


class _FakeFetcher(safe_fetch.SafeFetcher):
    async def robots_allows(self, url: str) -> bool:
        return True

    async def fetch_page(self, url: str, **_: Any) -> safe_fetch.FetchOutcome:
        page = _PAGES.get(url)
        if page is None:
            return safe_fetch.FetchFailed("not_found", 404, "")
        if page["ok"]:
            return safe_fetch.FetchOk(url, 200, "text/html", page["body"])
        return safe_fetch.FetchFailed(
            page["reason"], page["status"], "", None, page.get("host")
        )


async def _api_import(step: dict[str, Any]) -> list[Any]:
    o = await service.import_recipe_from_url(
        OWNER,
        household_id=HOUSEHOLD_ID,
        creator_id=OWNER_ID,
        url=step["url"],
        fetcher=_FakeFetcher(),
        readers={"tiktok": True, "facebook": False},
        text=step.get("text"),
        retry=step.get("retry") is True,
    )
    return [
        o.status, o.recipe_name, o.verification, o.from_memory, o.remembered_until is None,
        o.source and [o.source.kind, o.source.url, o.source.label], o.reader_failure,
        list(o.unresolved_lines), [p.code for p in o.problems],
        service.import_outcome_message(o),
    ]  # fmt: skip


def _memory_rows(url: str) -> dict[str, list[tuple[Any, ...]]]:
    q = {
        "refusals": "select host, status, round(extract(epoch from expires_at - "
        "refused_at) / 86400) from public.fetch_host_refusals order by 1",
        "dead": "select url_hash, url, status, case when expires_at is null then null "
        "else round(extract(epoch from expires_at - seen_at) / 86400) end "
        "from public.dead_links order by 2",
        "readers": "select reader, last_success_at is not null, last_failure_at is "
        "not null, last_failure_reason from public.social_reader_status order by 1",
        "import_rows": "select r.name, m.source_kind, m.source_url, m.source_text, "
        "m.source_text_origin, m.transcript, m.credit, m.unresolved_lines::text, "
        "m.problems::text from public.recipe_imports m "
        "join public.recipes r on r.id = m.recipe_id order by 1",
    }
    with psycopg.connect(url, autocommit=True) as conn:
        return {
            k: [tuple(r) for r in conn.execute(sql).fetchall()]  # pyright: ignore[reportCallIssue, reportArgumentType, reportUnknownArgumentType, reportUnknownVariableType, reportUnknownMemberType]
            for k, sql in q.items()
        }


def _ts_imports(
    urls: tuple[str, str], tmp_path: Path, steps: list[dict[str, Any]]
) -> Any:
    return run_ts(
        urls[0],
        urls[1],
        tmp_path,
        _TS_IMPORT,
        actor=user_actor(OWNER_ID, HOUSEHOLD_ID),
        householdId=HOUSEHOLD_ID,
        userId=OWNER_ID,
        pages=_PAGES,
        steps=steps,
    )


@pytest.fixture
def _tiktok_page() -> Iterator[None]:
    page = SERVER_DIR / "src/view/lib/fixtures/social/tiktok-video.html"
    _PAGES[_TIKTOK] = {"ok": True, "body": page.read_text()}
    yield
    _PAGES[_TIKTOK] = {"ok": True, "body": None}


@pytest.mark.usefixtures("_tiktok_page")
async def test_link_imports_split_between_the_servers_leave_typescripts_rows(
    twins: Twins, tmp_path: Path
) -> None:
    alone = _ts_imports((twins.ts_owner_url, twins.ts_app_url), tmp_path, _IMPORTS)
    mixed: list[Any] = []
    for index, step in enumerate(_IMPORTS):
        if index % 2:
            mixed.append(await _api_import(step))
        else:
            mixed += _ts_imports(
                (twins.mixed.owner_url, twins.mixed.app_url), tmp_path, [step]
            )
    assert mixed == alone
    assert [o[0] for o in alone] == [
        "unverified_needs_review", "duplicate", "site_refused", "site_refused",
        "not_found", "not_found", "not_found", "unverified_needs_review", "imported",
        "unverified_needs_review", "paste_needed", "invalid_link",
    ]  # fmt: skip
    assert [o[3] for o in alone][2:6] == [False, True, False, True]
    assert recipe_rows(twins.mixed.owner_url) == recipe_rows(twins.ts_owner_url)
    memory = _memory_rows(twins.ts_owner_url)
    assert _memory_rows(twins.mixed.owner_url) == memory
    # A refusal is remembered on the host that refused and the link's own; 404 for
    # 30 days, 410 for good; the TikTok reader's read is recorded.
    assert [r[:3] for r in memory["refusals"]] == [
        ("cdn.refuses.example", 403, 7), ("refuses.example", 403, 7)
    ]  # fmt: skip
    assert [(r[1], r[2], r[3]) for r in memory["dead"]] == [
        ("https://gone.example/forever", 410, None), ("https://gone.example/r", 404, 30)
    ]  # fmt: skip
    assert memory["readers"] == [("tiktok", True, False, None)]


@pytest.mark.usefixtures("_tiktok_page")
async def test_the_api_alone_imports_links_as_typescript_does_alone(
    twins: Twins, tmp_path: Path
) -> None:
    alone = _ts_imports((twins.ts_owner_url, twins.ts_app_url), tmp_path, _IMPORTS)
    assert [await _api_import(step) for step in _IMPORTS] == alone
    assert recipe_rows(twins.mixed.owner_url) == recipe_rows(twins.ts_owner_url)
    assert _memory_rows(twins.mixed.owner_url) == _memory_rows(twins.ts_owner_url)


async def test_shared_text_imports_as_typescript_does(
    twins: Twins, tmp_path: Path
) -> None:
    body = """
const I = await import(src + "/domain/recipe-import.ts");
const { liveRecipesStore } = await import(src + "/db/recipes.ts");
const { liveFoodsStore } = await import(src + "/db/foods.ts");
const { run } = await import(src + "/db/sql.ts");
const out = [];
for (const text of input.texts) {
    const o = await I.importRecipeFromSharedText({
        recipes: liveRecipesStore(), foods: liveFoodsStore(), fetcher: null,
        transaction: (fn) => run(async () => fn()),
    }, { householdId: input.householdId, creatorId: input.userId, text, credit: "Amy" });
    out.push([o.status, o.recipeName, I.importOutcomeMessage(o)]);
}
return out;
"""
    texts = ["Shakshuka\n4 eggs\n1 can tomatoes\n1. Simmer", "just words", "  "]
    alone = run_ts(
        twins.ts_owner_url, twins.ts_app_url, tmp_path, body,
        actor=user_actor(OWNER_ID, HOUSEHOLD_ID),
        householdId=HOUSEHOLD_ID, userId=OWNER_ID, texts=texts,
    )  # fmt: skip
    by_api: list[list[Any]] = []
    for text in texts:
        o = await service.import_recipe_from_shared_text(
            OWNER,
            household_id=HOUSEHOLD_ID,
            creator_id=OWNER_ID,
            text=text,
            credit="Amy",
        )
        by_api.append([o.status, o.recipe_name, service.import_outcome_message(o)])
    assert by_api == alone
    assert [o[0] for o in alone] == [
        "imported",
        "no_recipe_in_text",
        "no_recipe_in_text",
    ]
    assert recipe_rows(twins.mixed.owner_url) == recipe_rows(twins.ts_owner_url)
    assert (
        _memory_rows(twins.mixed.owner_url)["import_rows"]
        == _memory_rows(twins.ts_owner_url)["import_rows"]
    )


@pytest.mark.parametrize(
    ("link", "dns", "redirect", "status"),
    [
        ("https://169.254.169.254/latest/meta-data/", {}, None, "invalid_link"),
        ("https://[::1]/recipe", {}, None, "invalid_link"),
        # Even robots.txt is never asked of a private address.
        (
            "https://food.example/soup",
            {"food.example": ["10.0.0.5"]},
            None,
            "robots_disallowed",
        ),
        (
            "https://food.example/soup",
            {"food.example": ["93.184.216.34"]},
            "https://127.0.0.1/admin",
            "invalid_link",
        ),
        (
            "https://food.example/soup",
            {"food.example": ["93.184.216.34"], "inside.example": ["192.168.1.9"]},
            "https://inside.example/x",
            "invalid_link",
        ),
    ],
)
async def test_a_link_import_never_reaches_a_private_address(
    kitchen: RealDb,
    link: str,
    dns: dict[str, list[str]],
    redirect: str | None,
    status: str,
) -> None:
    pages = {("food.example", "/robots.txt"): response(404)}
    if redirect:
        pages["food.example", "/soup"] = response(302, headers={"location": redirect})
    net = FakeNet(dns, pages)
    o = await service.import_recipe_from_url(
        OWNER,
        household_id=HOUSEHOLD_ID,
        creator_id=OWNER_ID,
        url=link,
        fetcher=net.fetcher(),
        readers={},
    )
    assert o.status == status
    assert o.recipe_id is None
    # Only the public host was asked anything; nothing private was connected to.
    assert {r.headers.get("Host") for r in net.sent} <= {"food.example"}
    assert all("93.184.216.34" in r.url for r in net.sent)
    assert kitchen.scalar("select count(*) from public.recipes") == 0


# ---- aligning versions with the base and resetting one (``recipe-variants.ts``)

_TS_ALIGN = """
const V = await import(src + "/domain/recipe-variants.ts");
const R = await import(src + "/domain/recipes.ts");
const { liveRecipesStore, liveRecipeVariantsStore, recipeAlignTransaction } =
    await import(src + "/db/recipes.ts");
const { liveFoodsStore } = await import(src + "/db/foods.ts");
const recipes = liveRecipesStore();
const variants = liveRecipeVariantsStore();
const foods = liveFoodsStore();
const h = input.householdId;
const q = (x) => (x ? [x.amount, x.unit] : null);
const out = [];
for (const s of input.steps) {
    try {
        if (s.op === "setup") {
            const r = await R.createRecipe(recipes, {
                householdId: h, creatorId: input.userId, name: "Pancakes",
                yieldPortions: 2, tags: [],
            });
            for (const l of s.lines) {
                await R.addRecipeIngredientById(recipes, foods, {
                    householdId: h, recipeId: r.id, foodId: l.food,
                    amount: l.amount, unit: l.unit,
                });
            }
            for (const v of s.versions) {
                const line = v.on
                    ? (await recipes.listIngredients(h, r.id)).find((i) => i.foodId === v.on)
                    : null;
                await V.setRecipeVariant(recipes, foods, variants, {
                    householdId: h, recipeId: r.id, userId: v.user, action: v.action,
                    ingredientId: line?.id, amount: v.amount, unit: v.unit, foodId: v.food,
                });
            }
            out.push("ok");
            continue;
        }
        const r = (await recipes.listRecipes(h)).find((x) => x.name === "Pancakes");
        const base = await recipes.listIngredients(h, r.id);
        const all = await variants.listOverrides(h, r.id);
        if (s.op === "align") {
            const foodOf = (d) =>
                d.kind === "added" ? d.foodId : base.find((b) => b.id === d.ingredientId)?.foodId;
            const d = V.versionDifferences({ id: r.id, ingredients: base }, all, s.user)
                .find((x) => x.kind === s.kind && foodOf(x) === s.food);
            const res = await V.alignChange(
                { recipes, foods, variants, transaction: recipeAlignTransaction(r.id) },
                {
                    householdId: h, recipeId: r.id, userId: s.user,
                    ref: d?.ref ?? base.find((b) => b.foodId === s.food)?.id ?? "",
                    rowKey: s.stale ? "stale" : (d?.rowKey ?? ""),
                },
            );
            out.push([res.kind, res.removed, res.converted, res.kept.map((k) => [k.userId, k.action])]);
        } else if (s.op === "compare") {
            const c = V.compareVersions({ id: r.id, ingredients: base }, all, s.members);
            out.push([
                c.base.map((b) => [b.displayName, q(b.quantity)]),
                c.versions.map((v) => [v.userId, v.overrideCount, v.differences.map((d) =>
                    [d.kind, d.displayName, q(d.base), q(d.version), d.foodName ?? null])]),
                c.usingBase,
            ]);
        } else if (s.op === "preview") {
            const p = await V.previewReset(recipes, variants, {
                householdId: h, recipeId: r.id, userId: s.user,
            });
            out.push([p.userId, p.overrideCount, p.rowKeys.length, p.differences.map((d) =>
                [d.kind, d.displayName, q(d.base), q(d.version), d.foodName ?? null])]);
        } else if (s.op === "reset") {
            const keys = s.stale ? ["stale"]
                : all.filter((o) => V.sameMember(o.userId, s.user)).map(V.overrideKey);
            out.push(await V.resetVariant(recipes, variants, {
                householdId: h, recipeId: r.id, userId: s.user, rowKeys: keys,
                transaction: recipeAlignTransaction(r.id),
            }));
        }
    } catch (err) {
        out.push(err instanceof Error ? err.message : String(err));
    }
}
return out;
"""

_ALIGN_SETUP = {
    "op": "setup",
    "lines": [
        {"food": EGGS, "amount": 2, "unit": "each"},
        {"food": MILK, "amount": 200, "unit": "ml"},
    ],
    "versions": [
        {"user": OWNER_ID, "action": "amount", "on": MILK, "amount": 300, "unit": "ml"},
        {"user": ADMIN_ID, "action": "amount", "on": MILK, "amount": 0.3, "unit": "l"},
        {"user": MEMBER_ID, "action": "amount", "on": MILK, "amount": 150, "unit": "ml"},
        {"user": OWNER_ID, "action": "add", "food": FLOUR, "amount": 100, "unit": "g"},
        {"user": MEMBER_ID, "action": "add", "food": FLOUR, "amount": 50, "unit": "g"},
        {"user": ADMIN_ID, "action": "add", "food": FLOUR, "amount": 0.1, "unit": "kg"},
        {"user": OWNER_ID, "action": "food", "on": EGGS, "food": FLOUR, "amount": 120, "unit": "g"},
        {"user": MEMBER_ID, "action": "amount", "on": EGGS, "amount": 3, "unit": "each"},
        {"user": ADMIN_ID, "action": "remove", "on": EGGS},
    ],
}  # fmt: skip

_MEMBERS = [OWNER_ID, ADMIN_ID, MEMBER_ID]

_ALIGN_STEPS: list[dict[str, Any]] = [
    {"op": "compare", "members": _MEMBERS},
    {"op": "align", "user": OWNER_ID, "kind": "amount", "food": MILK},
    {"op": "align", "user": OWNER_ID, "kind": "amount", "food": MILK},
    {"op": "align", "user": MEMBER_ID, "kind": "amount", "food": MILK, "stale": True},
    {"op": "align", "user": ADMIN_ID, "kind": "removed", "food": EGGS},
    {"op": "align", "user": OWNER_ID, "kind": "added", "food": FLOUR},
    {"op": "align", "user": OWNER_ID, "kind": "swapped", "food": EGGS},
    {"op": "compare", "members": _MEMBERS},
    {"op": "preview", "user": MEMBER_ID},
    {"op": "reset", "user": MEMBER_ID, "stale": True},
    {"op": "reset", "user": MEMBER_ID},
    {"op": "preview", "user": MEMBER_ID},
    {"op": "compare", "members": _MEMBERS},
]


def _q(x: service.Quantity | None) -> list[Any] | None:
    return None if x is None else [x.amount, x.unit]


def _diff(d: service.VersionDifference) -> list[Any]:
    return [d.kind, d.display_name, _q(d.base), _q(d.version), d.food_name]


async def _api_align(step: dict[str, Any]) -> Any:
    db = service.Db(OWNER)
    h = HOUSEHOLD_ID
    try:
        r = next(
            x for x in await db.list_recipes(h, "verified") if x.name == "Pancakes"
        )
        base = await db.list_ingredients(h, r.id)
        all_rows = await db.list_overrides(h, r.id)
        match step["op"]:
            case "align":

                def food_of(d: service.VersionDifference) -> str | None:
                    if d.kind == "added":
                        return d.food_id
                    return next(b.food_id for b in base if b.id == d.ingredient_id)

                found = [
                    d
                    for d in service.version_differences(
                        r.id, base, all_rows, step["user"]
                    )
                    if d.kind == step["kind"] and food_of(d) == step["food"]
                ]
                ref = (
                    found[0].ref
                    if found
                    else next((b.id for b in base if b.food_id == step["food"]), "")
                )
                key = (
                    "stale"
                    if step.get("stale")
                    else (found[0].row_key if found else "")
                )
                res = await service.align_change(
                    OWNER, household_id=h, recipe_id=r.id, user_id=step["user"],
                    ref=ref, row_key=key,
                )  # fmt: skip
                return [
                    res.kind,
                    res.removed,
                    res.converted,
                    [list(k) for k in res.kept],
                ]
            case "compare":
                c = service.compare_versions(r.id, base, all_rows, step["members"])
                return [
                    [[b.display_name, _q(b.quantity)] for b in c.base],
                    [
                        [v.user_id, v.override_count, [_diff(d) for d in v.differences]]
                        for v in c.versions
                    ],
                    c.using_base,
                ]
            case "preview":
                p = await service.preview_reset(
                    db, household_id=h, recipe_id=r.id, user_id=step["user"]
                )
                return [
                    p.user_id, p.override_count, len(p.row_keys),
                    [_diff(d) for d in p.differences],
                ]  # fmt: skip
            case _:
                keys = (
                    ["stale"]
                    if step.get("stale")
                    else [
                        service.override_key(o)
                        for o in all_rows
                        if service.same_member(o.user_id, step["user"])
                    ]
                )
                return await service.reset_variant(
                    OWNER, household_id=h, recipe_id=r.id, user_id=step["user"],
                    row_keys=keys,
                )  # fmt: skip
    except service.ApiError as err:
        return str(err.detail)


def _ts_align(
    urls: tuple[str, str], tmp_path: Path, steps: list[dict[str, Any]]
) -> Any:
    return run_ts(
        urls[0], urls[1], tmp_path, _TS_ALIGN,
        actor=user_actor(OWNER_ID, HOUSEHOLD_ID),
        householdId=HOUSEHOLD_ID, userId=OWNER_ID, steps=steps,
    )  # fmt: skip


async def test_aligning_and_resetting_versions_leave_typescripts_rows(
    twins: Twins, tmp_path: Path
) -> None:
    alone = _ts_align(
        (twins.ts_owner_url, twins.ts_app_url), tmp_path, [_ALIGN_SETUP, *_ALIGN_STEPS]
    )
    mixed_urls = (twins.mixed.owner_url, twins.mixed.app_url)
    assert _ts_align(mixed_urls, tmp_path, [_ALIGN_SETUP]) == ["ok"]
    by_api = [await _api_align(step) for step in _ALIGN_STEPS]
    assert ["ok", *by_api] == alone
    assert recipe_rows(twins.mixed.owner_url) == recipe_rows(twins.ts_owner_url)
    # The owner's 300 ml goes to the base: the admin's 0.3 l is the same and goes,
    # the member's 150 ml stays.
    assert alone[2] == ["amount", 2, 0, [[MEMBER_ID, "amount"]]]
    assert alone[3] == "That change no longer exists."
    assert alone[4] == "Their change changed; look again."
    assert alone[5].startswith("A removed ingredient can't be aligned")
    # The member's own 50 g of flour becomes an amount on the new base line.
    assert alone[6] == ["added", 2, 1, [[MEMBER_ID, "amount"]]]
    assert alone[10] == "Their version changed; look again."
    assert alone[12] == "That person has no version of this recipe."


def test_recipes_reaches_the_kitchen_only_through_its_service() -> None:
    """Q40: a domain calls another domain's service, never its repository. A cook
    takes the item locks through ``kitchen.service.lock_items``."""
    source = Path(service.__file__).read_text(encoding="utf-8")
    imported: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ImportFrom) and node.module:
            imported |= {f"{node.module}.{alias.name}" for alias in node.names}
            imported.add(node.module)
        elif isinstance(node, ast.Import):
            imported |= {alias.name for alias in node.names}
    kitchen = sorted(i for i in imported if "domains.kitchen" in i)
    assert kitchen == [
        "foodable_api.domains.kitchen",
        "foodable_api.domains.kitchen.service",
    ]


# --- A shared recipe's name beside the household's own ------------------------

_TS_UNIQUE_NAME = """
const { uniqueRecipeName } = await import(server + "/src/domain/sharing-import.ts");
return input.map(([name, existing]) => uniqueRecipeName(name, existing));
"""

# Every character either side counts as space, and a few neither does.
_EDGE_SPACES = [
    chr(c)
    for c in (
        *range(0x09, 0x0E), 0x1C, 0x1D, 0x1E, 0x1F, 0x20, 0x85, 0xA0, 0x1680, 0x180E,
        0x2000, 0x200A, 0x200B, 0x2028, 0x2029, 0x202F, 0x205F, 0x3000, 0xFEFF,
    )
]  # fmt: skip


def test_a_shared_name_that_collides_is_cut_and_numbered_as_typescript_does() -> None:
    cases: list[list[Any]] = []
    for space in _EDGE_SPACES:
        for at in (194, 195, 196):
            name = "a" * at + space * 3 + "b" * (210 - at)
            cases.append([name, [name]])
            cases.append([name, [name, name[:195].rstrip() + " (2)"]])
    cases.append(["Soup", ["soup", "SOUP (2)"]])
    cases.append(["🍲" * 120, ["🍲" * 120]])
    expected = bun_eval(_TS_UNIQUE_NAME, cases)
    got = [service.unique_recipe_name(name, existing) for name, existing in cases]
    diffs = [
        (repr(name[190:200]), want, have)
        for (name, _), want, have in zip(cases, expected, got, strict=True)
        if want != have
    ]
    assert diffs == []


def test_an_override_row_keeps_the_timestamp_text_postgres_json_gives() -> None:
    # Rows come through json_agg, as in the Bun store, so a row key's timestamp
    # is the text Postgres's JSON writes, which the pages post back.
    row = {
        "id": "o1",
        "household_id": "h",
        "recipe_id": "r",
        "user_id": "u",
        "ingredient_id": None,
        "action": "add",
        "amount": None,
        "unit": None,
        "food_id": None,
        "display_name": "Salt",
        "created_at": "2026-11-27T09:00:00+00:00",
        "updated_at": "2026-11-27T09:00:00.25+00:00",
    }
    o = service.override_from_row(row)
    assert o.created_at == "2026-11-27T09:00:00+00:00"
    assert service.override_key(o) == "o1@2026-11-27T09:00:00.25+00:00"


# ----------------------------------------------------------------------------
# The week plan's pure rules, ported from d3bb0311's plan.test.ts: the day and
# servings checks, how a repeat is named, when two repeats meet, and which days a
# repeat fills.
# ----------------------------------------------------------------------------


RULE_HOUSEHOLD = "11111111-1111-4111-8111-111111111111"
RULE_RECIPE = "22222222-2222-4222-8222-222222222222"
RULE_ID = "33333333-3333-4333-8333-333333333333"


def rule(**over: object) -> PlanRule:
    base = PlanRule(
        id=RULE_ID,
        household_id=RULE_HOUSEHOLD,
        recipe_id=RULE_RECIPE,
        slot="dinner",
        servings=2,
        starts_on="2026-11-02",  # a Monday
        repeat="daily",
        days=(),
        ends_on=None,
        skipped_on=(),
        member_ids=(),
        created_by=None,
        created_at="2026-11-01T10:00:00+00:00",
    )
    return dataclasses.replace(base, **over)  # type: ignore[arg-type]


def dates_of(rules: list[PlanRule], date_from: str, date_to: str) -> list[str]:
    return [e.date for e in service.expand_rules(rules, date_from, date_to)]


def one_off(**over: object) -> RecipePlan:
    base = RecipePlan(
        id="one",
        household_id=RULE_HOUSEHOLD,
        recipe_id=RULE_RECIPE,
        date="2026-11-03",
        slot="dinner",
        servings=8,
        member_ids=(),
        created_by=None,
        created_at="2026-11-02T10:00:00+00:00",
    )
    return dataclasses.replace(base, **over)  # type: ignore[arg-type]


def shape(**over: object) -> RuleShape:
    base = RuleShape(
        starts_on="2026-11-02", ends_on=None, repeat="daily", days=(), skipped_on=()
    )
    return dataclasses.replace(base, **over)  # type: ignore[arg-type]


def test_a_real_day_that_is_today_or_later_passes_the_day_check() -> None:
    assert service.check_plan_day("2026-11-12", "2026-11-12") == "2026-11-12"
    assert service.check_plan_day("2026-12-01", "2026-11-12") == "2026-12-01"


def test_yesterday_and_a_malformed_day_are_refused() -> None:
    with pytest.raises(service.PlanInputError, match=r"Pick today or a later day."):
        service.check_plan_day("2026-11-11", "2026-11-12")
    with pytest.raises(service.PlanInputError):
        service.check_plan_day("tomorrow", "2026-11-12")


def test_servings_are_allowed_up_to_the_ceiling_and_refused_above_it() -> None:
    assert service.PLAN_SERVINGS_MAX == 999
    assert service.check_plan_servings_capped(999) == 999
    with pytest.raises(
        service.PlanInputError, match=r"Keep it to 999 servings or fewer."
    ):
        service.check_plan_servings_capped(1000)
    with pytest.raises(service.PlanInputError):
        service.check_plan_servings_capped(0)


def test_one_offs_and_repeat_days_are_one_list_in_day_meal_then_planning_order() -> (
    None
):
    entries = service.plan_entries(
        [one_off(id="late", date="2026-11-04"), one_off(id="lunch", slot="lunch")],
        [rule(servings=2)],
        "2026-11-03",
        "2026-11-04",
    )
    assert [f"{e.date} {e.slot} {e.servings:g}" for e in entries] == [
        "2026-11-03 lunch 8",
        "2026-11-03 dinner 2",
        "2026-11-04 dinner 2",
        "2026-11-04 dinner 8",
    ]


def test_the_same_recipe_day_and_meal_twice_is_shown_as_both_never_summed() -> None:
    first = rule(id="a" * 8 + "-0000-4000-8000-000000000000", servings=2)
    second = rule(
        id="b" * 8 + "-0000-4000-8000-000000000000",
        servings=3,
        created_at="2026-11-01T11:00:00+00:00",
    )
    entries = service.plan_entries(
        [one_off()], [second, first], "2026-11-03", "2026-11-03"
    )
    assert [(e.id, e.servings) for e in entries] == [
        (f"rule:{first.id}:2026-11-03", 2),
        (f"rule:{second.id}:2026-11-03", 3),
        ("one", 8),
    ]


def test_each_repeat_pattern_is_named_in_words() -> None:
    def words(**over: object) -> str:
        r = rule(**over)
        return service.repeat_pattern_words(r.repeat, r.days, r.starts_on)

    assert words(repeat="daily") == "every day"
    # 2026-11-03 is a Tuesday.
    assert words(repeat="weekly", starts_on="2026-11-03") == "every week on Tuesday"
    assert words(repeat="weekdays") == "on weekdays"
    assert words(repeat="days", days=(6, 1, 3)) == "on Mon, Wed and Sat"
    assert words(repeat="days", days=(0,)) == "on Sun"


def test_two_repeats_meet_on_a_day_both_name_inside_both_ranges() -> None:
    assert service.rules_share_day(shape(), shape(repeat="weekly"))
    # Mondays and Tuesdays never meet.
    assert not service.rules_share_day(
        shape(repeat="days", days=(1,)), shape(repeat="days", days=(2,))
    )
    # The first ends the day before the second starts.
    assert not service.rules_share_day(
        shape(ends_on="2026-11-15"), shape(starts_on="2026-11-16")
    )
    assert service.rules_share_day(
        shape(ends_on="2026-11-16"), shape(starts_on="2026-11-16")
    )


def test_a_once_is_its_start_day_and_a_skipped_day_is_a_day_not_held() -> None:
    once = shape(repeat="once", starts_on="2026-11-10")
    assert service.rules_share_day(shape(), once)
    assert not service.rules_share_day(shape(skipped_on=("2026-11-10",)), once)
    # A skip hides one meeting, not the next week's.
    assert service.rules_share_day(
        shape(skipped_on=("2026-11-10",)),
        shape(repeat="weekly", starts_on="2026-11-10"),
    )


def test_an_entry_carries_the_rules_recipe_meal_servings_and_a_day_id() -> None:
    [entry] = service.expand_rules([rule()], "2026-11-03", "2026-11-03")
    assert entry == RecipePlan(
        id=f"rule:{RULE_ID}:2026-11-03",
        household_id=RULE_HOUSEHOLD,
        recipe_id=RULE_RECIPE,
        date="2026-11-03",
        slot="dinner",
        servings=2,
        member_ids=(),
        created_by=None,
        created_at="2026-11-01T10:00:00+00:00",
        rule_id=RULE_ID,
    )


def test_an_entry_carries_the_people_its_repeat_is_for() -> None:
    entries = service.expand_rules(
        [rule(member_ids=("alice", "bob"))], "2026-11-03", "2026-11-04"
    )
    assert [e.member_ids for e in entries] == [("alice", "bob"), ("alice", "bob")]


def test_every_day_fills_the_range_from_the_start_day() -> None:
    assert dates_of([rule()], "2026-10-30", "2026-11-04") == [
        "2026-11-02",
        "2026-11-03",
        "2026-11-04",
    ]


def test_every_week_falls_on_the_start_days_weekday_only() -> None:
    assert dates_of(
        [rule(repeat="weekly", starts_on="2026-11-04")], "2026-11-01", "2026-11-30"
    ) == ["2026-11-04", "2026-11-11", "2026-11-18", "2026-11-25"]


def test_weekdays_are_monday_to_friday_across_a_week_boundary() -> None:
    assert dates_of(
        [rule(repeat="weekdays", starts_on="2026-11-05")], "2026-11-05", "2026-11-12"
    ) == [
        "2026-11-05",
        "2026-11-06",
        "2026-11-09",
        "2026-11-10",
        "2026-11-11",
        "2026-11-12",
    ]


def test_picked_days_use_0_for_sunday() -> None:
    assert dates_of(
        [rule(repeat="days", days=(0, 3, 6))], "2026-11-02", "2026-11-15"
    ) == [
        "2026-11-04",
        "2026-11-07",
        "2026-11-08",
        "2026-11-11",
        "2026-11-14",
        "2026-11-15",
    ]


def test_once_is_the_start_day_alone() -> None:
    assert dates_of([rule(repeat="once")], "2026-11-01", "2026-12-31") == ["2026-11-02"]


def test_nothing_before_the_start_day_or_after_the_end_day_both_included() -> None:
    r = rule(starts_on="2026-11-04", ends_on="2026-11-06")
    assert dates_of([r], "2026-11-01", "2026-11-30") == [
        "2026-11-04",
        "2026-11-05",
        "2026-11-06",
    ]
    assert dates_of([r], "2026-11-07", "2026-11-30") == []
    assert dates_of([r], "2026-10-01", "2026-11-03") == []


def test_a_rule_ended_before_it_started_has_no_days() -> None:
    assert (
        dates_of(
            [rule(starts_on="2026-11-04", ends_on="2026-11-03")],
            "2026-11-01",
            "2026-11-30",
        )
        == []
    )


def test_skipped_days_are_left_out_and_the_rest_stay() -> None:
    assert dates_of([rule(skipped_on=("2026-11-03",))], "2026-11-02", "2026-11-04") == [
        "2026-11-02",
        "2026-11-04",
    ]


def test_several_rules_come_back_in_day_then_meal_order() -> None:
    lunch = rule(
        id="44444444-4444-4444-8444-444444444444",
        slot="lunch",
        starts_on="2026-11-03",
        repeat="once",
    )
    out = service.expand_rules(
        [rule(ends_on="2026-11-03"), lunch], "2026-11-02", "2026-11-03"
    )
    assert [f"{e.date} {e.slot}" for e in out] == [
        "2026-11-02 dinner",
        "2026-11-03 lunch",
        "2026-11-03 dinner",
    ]


def test_a_range_with_the_end_before_the_start_is_empty() -> None:
    assert dates_of([rule()], "2026-11-05", "2026-11-04") == []


def test_the_spring_forward_and_fall_back_weeks_have_no_lost_or_doubled_day() -> None:
    # Calendar days are dates, not instants: 2026-03-08 and 2026-11-01 are the
    # Los Angeles changes, and every day is there once.
    assert dates_of([rule(starts_on="2026-03-05")], "2026-03-05", "2026-03-12") == [
        f"2026-03-{d:02d}" for d in range(5, 13)
    ]
    assert dates_of(
        [rule(repeat="weekdays", starts_on="2026-03-05")], "2026-03-05", "2026-03-12"
    ) == [
        "2026-03-05",
        "2026-03-06",
        "2026-03-09",
        "2026-03-10",
        "2026-03-11",
        "2026-03-12",
    ]
    assert dates_of(
        [rule(repeat="days", days=(0,), starts_on="2026-03-01")],
        "2026-03-01",
        "2026-03-15",
    ) == ["2026-03-01", "2026-03-08", "2026-03-15"]
    assert dates_of(
        [rule(repeat="weekly", starts_on="2026-10-25")], "2026-10-25", "2026-11-15"
    ) == ["2026-10-25", "2026-11-01", "2026-11-08", "2026-11-15"]


# ----------------------------------------------------------------------------
# Planning a recipe and changing a planned entry against the real database,
# ported from d3bb0311's plan.test.ts "planRecipe" and "updatePlannedRecipe"
# (which ran on the memory store).
# ----------------------------------------------------------------------------


HH = HOUSEHOLD_ID
TODAY = "2026-11-12"  # a Thursday
ALICE = OWNER_ID
BOB = ADMIN_ID


class Kitchen:
    def __init__(self, chili: Any, bowls: Any) -> None:
        self.db = service.Db(OWNER)
        self.store = service.PlanStore(self.db)
        self.chili = chili
        self.bowls = bowls

    async def plan(self, **over: Any) -> service.Planned | None:
        args: dict[str, Any] = {
            "household_id": HH,
            "recipe_id": self.chili.id,
            "recipe_name": self.chili.name,
            "recipe_is_draft": False,
            "recipe_yield": 4,
            "day": "2026-11-13",
            "slot": "dinner",
            "servings": None,
            "repeat": None,
            "days": None,
            "member_ids": None,
            "member_portions": None,
            "today": TODAY,
            "created_by": OWNER_ID,
        }
        args.update(over)
        return await service.plan_recipe(self.store, **args)

    async def update(self, plan_id: str, **patch: Any) -> service.PlanUpdate | None:
        return await service.update_planned_recipe(
            self.store,
            self.db,
            HH,
            plan_id,
            service.PlanPatch(**patch),
            today=TODAY,
        )

    async def all(self) -> list[service.RecipePlan]:
        return await self.store.list_plans(HH, "2026-11-01", "2027-01-31")


@pytest.fixture
async def k(kitchen: RealDb) -> Kitchen:
    db = service.Db(OWNER)
    chili = await service.create_recipe(
        db, household_id=HH, creator_id=OWNER_ID, name="Beef chili", yield_portions=4
    )
    bowls = await service.create_recipe(
        db,
        household_id=HH,
        creator_id=OWNER_ID,
        name="Burrito bowls",
        yield_portions=2,
    )
    return Kitchen(chili, bowls)


# ---- planRecipe


async def test_a_recipe_is_planned_at_its_yield_when_no_servings_are_given(
    k: Kitchen,
) -> None:
    out = await k.plan()
    assert out is not None
    assert out.already_planned is False
    p = out.plan
    assert (p.recipe_id, p.date, p.slot, p.servings, p.created_by) == (
        k.chili.id,
        "2026-11-13",
        "dinner",
        4,
        OWNER_ID,
    )


async def test_a_draft_is_never_planned_once_or_repeating(k: Kitchen) -> None:
    for repeat in ("once", "weekly"):
        with pytest.raises(
            service.PlanInputError, match=r"That recipe is a draft; save it first."
        ):
            await k.plan(repeat=repeat, recipe_is_draft=True)
    assert await k.all() == []
    assert await k.store.list_rules(HH) == []


async def test_a_plan_keeps_its_people_and_the_plan_already_there_keeps_its_own(
    k: Kitchen,
) -> None:
    out = await k.plan(member_ids=[ALICE, BOB, ALICE])
    assert out is not None
    assert out.plan.member_ids == (ALICE, BOB)
    again = await k.plan(member_ids=[BOB])
    assert again is not None
    assert again.already_planned is True
    assert again.plan.member_ids == (ALICE, BOB)
    none = await k.plan(slot="lunch")
    assert none is not None
    assert none.plan.member_ids == ()


async def test_named_people_plan_exactly_their_saved_portions_or_one_each(
    k: Kitchen,
) -> None:
    out = await k.plan(member_ids=[ALICE, BOB], member_portions={ALICE: 2})
    # Alice eats 2, Bob has no saved portion and counts 1: 3, not the yield of 4.
    assert out is not None
    assert out.plan.servings == 3
    one = await k.plan(slot="lunch", member_ids=[BOB])
    assert one is not None
    assert one.plan.servings == 1
    # Servings given with people are ignored.
    asked = await k.plan(
        slot="snack", servings=6, member_ids=[ALICE], member_portions={ALICE: 2}
    )
    assert asked is not None
    assert asked.plan.servings == 2
    sixes = await k.plan(day="2026-11-14", servings=6)
    assert sixes is not None
    assert sixes.plan.servings == 6
    nobody = await k.plan(slot="breakfast")
    assert nobody is not None
    assert nobody.plan.servings == 4


async def test_an_upper_case_member_id_is_stored_and_sized_as_its_lower_case_form(
    k: Kitchen,
) -> None:
    out = await k.plan(member_ids=[ALICE.upper()], member_portions={ALICE: 2})
    assert out is not None
    assert (out.plan.member_ids, out.plan.servings) == ((ALICE,), 2)


async def test_a_repeat_keeps_its_people_and_a_day_moved_off_it_takes_them_along(
    k: Kitchen,
) -> None:
    out = await k.plan(repeat="daily", member_ids=[ALICE])
    assert out is not None
    assert out.plan.member_ids == (ALICE,)
    moved = await k.store.move_plan(HH, out.plan.id, "2026-11-20", "lunch")
    assert moved is not None
    assert moved.already_planned is False
    assert moved.plan.member_ids == (ALICE,)
    assert not moved.plan.id.startswith("rule:")


async def test_members_must_be_a_list_of_ids(k: Kitchen) -> None:
    with pytest.raises(service.PlanInputError):
        await k.plan(member_ids=[""])


async def test_the_same_recipe_day_and_slot_twice_is_one_plan(k: Kitchen) -> None:
    first = await k.plan()
    again = await k.plan(servings=9)
    assert first is not None
    assert again is not None
    assert again.already_planned is True
    assert again.plan.id == first.plan.id
    assert len(await k.store.list_plans(HH, "2026-11-13", "2026-11-13")) == 1
    lunch = await k.plan(slot="lunch")
    assert lunch is not None
    assert lunch.already_planned is False


async def test_a_past_day_a_bad_slot_and_too_many_servings_are_refused_writing_nothing(
    k: Kitchen,
) -> None:
    with pytest.raises(service.PlanInputError, match=r"Pick today or a later day."):
        await k.plan(day="2026-11-11")
    with pytest.raises(service.PlanInputError):
        await k.plan(slot="brunch")
    with pytest.raises(
        service.PlanInputError, match=r"Keep it to 999 servings or fewer."
    ):
        await k.plan(servings=1000)
    assert await k.all() == []


async def test_a_recipe_the_household_does_not_have_is_not_planned(
    k: Kitchen,
) -> None:
    out = await k.plan(recipe_id="00000000-0000-4000-8000-0000000000ee")
    assert out is None
    assert await k.all() == []


# ---- updatePlannedRecipe


async def weekly(k: Kitchen) -> str:
    """A weekly series from Thursday 12 Nov: 11-12, 11-19, 11-26, 12-03, ..."""
    out = await k.plan(day=TODAY, servings=2, repeat="weekly")
    assert out is not None
    assert out.plan.rule_id is not None
    return out.plan.rule_id


async def test_a_one_off_changes_day_meal_and_servings_in_place_and_keeps_its_id(
    k: Kitchen,
) -> None:
    one = await k.plan(servings=2)
    assert one is not None
    out = await k.update(one.plan.id, day="2026-11-14", slot="lunch", servings=3)
    assert out is not None
    assert out.unchanged is False
    assert (out.plan.id, out.plan.date, out.plan.slot, out.plan.servings) == (
        one.plan.id,
        "2026-11-14",
        "lunch",
        3,
    )
    assert out.repeat == "once"
    assert (out.created_plan_id, out.created_rule_id) == (None, None)
    assert [p.id for p in await k.all()] == [one.plan.id]
    assert await k.store.list_rules(HH) == []


async def test_a_one_off_edited_twice_stays_one_entry(k: Kitchen) -> None:
    one = await k.plan(servings=2)
    assert one is not None
    first = await k.update(one.plan.id, recipe_id=k.bowls.id)
    assert first is not None
    assert (first.plan.recipe_id, first.plan.date, first.plan.servings) == (
        k.bowls.id,
        "2026-11-13",
        2,
    )
    assert first.created_plan_id == first.plan.id
    second = await k.update(first.plan.id, day="2026-11-15")
    assert second is not None
    assert (second.plan.id, second.plan.recipe_id, second.plan.date) == (
        first.plan.id,
        k.bowls.id,
        "2026-11-15",
    )
    left = await k.all()
    assert [p.recipe_id for p in left] == [k.bowls.id]


async def test_one_day_of_a_series_changes_that_day_only(k: Kitchen) -> None:
    rule_id = await weekly(k)
    before = await k.store.get_rule(HH, rule_id)
    out = await k.update(
        service.rule_entry_id(rule_id, "2026-11-26"), slot="lunch", servings=5
    )
    assert out is not None
    assert out.unchanged is False
    assert (out.plan.date, out.plan.slot, out.plan.servings) == (
        "2026-11-26",
        "lunch",
        5,
    )
    assert out.plan.rule_id is None
    assert out.repeat == "once"
    assert out.created_plan_id == out.plan.id
    after = await k.store.get_rule(HH, rule_id)
    assert after is not None
    assert before is not None
    assert (after.ends_on, after.repeat, after.skipped_on) == (
        None,
        "weekly",
        ("2026-11-26",),
    )
    assert after.starts_on == before.starts_on
    dinners = [p.date for p in await k.all() if p.slot == "dinner"]
    assert "2026-12-03" in dinners
    assert "2026-11-26" not in dinners
    # A servings-only change takes the day off the series as well.
    lone = await k.update(service.rule_entry_id(rule_id, "2026-12-03"), servings=6)
    assert lone is not None
    assert (lone.plan.date, lone.plan.servings, lone.plan.rule_id) == (
        "2026-12-03",
        6,
        None,
    )
    again = await k.store.get_rule(HH, rule_id)
    assert again is not None
    assert again.skipped_on == ("2026-11-26", "2026-12-03")


async def test_one_day_of_a_series_with_a_new_recipe_is_a_one_off_of_that_recipe(
    k: Kitchen,
) -> None:
    rule_id = await weekly(k)
    out = await k.update(
        service.rule_entry_id(rule_id, "2026-11-19"), recipe_id=k.bowls.id
    )
    assert out is not None
    assert (out.plan.recipe_id, out.plan.date, out.plan.slot, out.plan.servings) == (
        k.bowls.id,
        "2026-11-19",
        "dinner",
        2,
    )
    assert out.plan.rule_id is None
    kept = await k.store.get_rule(HH, rule_id)
    assert kept is not None
    assert kept.recipe_id == k.chili.id
    on = [p.recipe_id for p in await k.all() if p.date == "2026-11-19"]
    assert on == [k.bowls.id]


async def test_a_save_with_nothing_changed_writes_nothing(k: Kitchen) -> None:
    rule_id = await weekly(k)
    await k.store.remove_plan(HH, service.rule_entry_id(rule_id, "2026-11-19"))
    await k.store.end_rule_before(HH, rule_id, "2026-12-11")
    rule_before = await k.store.get_rule(HH, rule_id)
    week_before = await k.all()
    entry = next(p for p in week_before if p.date == "2026-11-26")
    out = await k.update(
        entry.id,
        recipe_id=entry.recipe_id,
        day="2026-11-26",
        slot="dinner",
        servings=entry.servings,
        repeat="weekly",
    )
    assert out is not None
    assert out.unchanged is True
    assert out.plan == entry
    assert (out.created_plan_id, out.created_rule_id) == (None, None)
    assert await k.store.get_rule(HH, rule_id) == rule_before
    assert await k.all() == week_before
    assert rule_before is not None
    assert (rule_before.ends_on, rule_before.skipped_on) == (
        "2026-12-10",
        ("2026-11-19",),
    )
    empty = await k.update(entry.id)
    assert empty is not None
    assert empty.unchanged is True


async def test_a_repeat_changed_on_a_series_day_ends_the_old_series_and_starts_the_new(
    k: Kitchen,
) -> None:
    rule_id = await weekly(k)
    out = await k.update(service.rule_entry_id(rule_id, "2026-11-26"), repeat="daily")
    assert out is not None
    assert out.unchanged is False
    assert out.repeat == "daily"
    assert (out.plan.date, out.plan.recipe_id, out.plan.slot, out.plan.servings) == (
        "2026-11-26",
        k.chili.id,
        "dinner",
        2,
    )
    assert out.plan.rule_id is not None
    assert out.plan.rule_id != rule_id
    assert (out.created_plan_id, out.created_rule_id) == (None, out.plan.rule_id)
    old = await k.store.get_rule(HH, rule_id)
    assert old is not None
    assert old.ends_on == "2026-11-25"
    dates = [p.date for p in await k.all()]
    assert dates[:3] == ["2026-11-12", "2026-11-19", "2026-11-26"]
    assert "2026-11-27" in dates
    assert "2026-11-28" in dates
    assert dates.count("2026-11-26") == 1
    assert [p.date for p in await k.all() if p.rule_id == rule_id] == [
        "2026-11-12",
        "2026-11-19",
    ]


async def test_a_new_recipe_and_a_new_repeat_in_one_save_start_the_new_series(
    k: Kitchen,
) -> None:
    rule_id = await weekly(k)
    out = await k.update(
        service.rule_entry_id(rule_id, "2026-11-26"),
        recipe_id=k.bowls.id,
        repeat="weekdays",
    )
    assert out is not None
    assert (out.plan.recipe_id, out.plan.date, out.repeat) == (
        k.bowls.id,
        "2026-11-26",
        "weekdays",
    )
    week = await k.all()
    assert [p.date for p in week if p.recipe_id == k.bowls.id][:4] == [
        "2026-11-26",
        "2026-11-27",
        "2026-11-30",
        "2026-12-01",
    ]
    assert [p.date for p in week if p.recipe_id == k.chili.id] == [
        "2026-11-12",
        "2026-11-19",
    ]
    old = await k.store.get_rule(HH, rule_id)
    assert old is not None
    assert old.ends_on == "2026-11-25"


async def test_an_id_that_names_no_plan_is_none(k: Kitchen) -> None:
    assert await k.update("00000000-0000-4000-8000-0000000000ee", servings=2) is None


# The rest of d3bb0311 plan.test.ts "updatePlannedRecipe" and its nested groups.

_UUID_NONE = "00000000-0000-4000-8000-0000000000ef"


async def _update(
    k: Kitchen,
    plan_id: str,
    patch: service.PlanPatch,
    **extra: Any,
) -> service.PlanUpdate | None:
    return await service.update_planned_recipe(
        k.store, k.db, HH, plan_id, patch, today=TODAY, **extra
    )


async def _series(k: Kitchen, repeat: str, **over: Any) -> tuple[str, Any]:
    """A series of ``repeat`` from Thursday 12 Nov, and its day-id maker."""
    args: dict[str, Any] = {"day": TODAY, "servings": 2, "repeat": repeat}
    args.update(over)
    out = await k.plan(**args)
    assert out is not None
    rule_id = out.plan.rule_id
    assert rule_id is not None

    def day_id(day: str) -> str:
        return service.rule_entry_id(rule_id, day)

    return rule_id, day_id


async def _once(k: Kitchen, day: str, **over: Any) -> service.RecipePlan:
    out = await k.plan(day=day, servings=2, **over)
    assert out is not None
    return out.plan


def _dates(week: list[service.RecipePlan]) -> list[str]:
    return [p.date for p in week]


async def test_a_day_moved_earlier_with_a_new_repeat_ends_the_old_series_before_the_new_day(
    k: Kitchen,
) -> None:
    rule_id, day = await _series(k, "weekly")
    out = await k.update(day("2026-11-26"), day="2026-11-16", repeat="weekdays")
    assert out is not None
    assert (out.plan.date, out.repeat) == ("2026-11-16", "weekdays")
    old = await k.store.get_rule(HH, rule_id)
    assert old is not None
    assert old.ends_on == "2026-11-15"
    week = await k.all()
    dates = _dates(week)
    assert dates[0] == "2026-11-12"
    assert dates[1:4] == ["2026-11-16", "2026-11-17", "2026-11-18"]
    assert dates.count("2026-11-19") == 1
    assert next(p for p in week if p.date == "2026-11-19").rule_id != rule_id


async def test_a_repeat_changed_on_a_day_of_an_ended_series_keeps_the_series_end_day(
    k: Kitchen,
) -> None:
    rule_id, day = await _series(k, "weekly")
    await k.store.end_rule_before(HH, rule_id, "2026-12-15")
    out = await k.update(day("2026-12-03"), repeat="daily")
    assert out is not None
    assert out.plan.date == "2026-12-03"
    new_rule = await k.store.get_rule(HH, cast(str, out.plan.rule_id))
    assert new_rule is not None
    assert new_rule.ends_on == "2026-12-14"
    week = await k.all()
    assert [p.date for p in week if p.rule_id == new_rule.id][-1] == "2026-12-14"
    assert "2026-12-15" not in _dates(week)


async def test_a_series_day_moved_past_its_last_day_while_its_repeat_changes_is_refused(
    k: Kitchen,
) -> None:
    rule_id, day = await _series(k, "weekly")
    await k.store.end_rule_before(HH, rule_id, "2026-12-15")
    before = await k.all()
    with pytest.raises(
        service.PlanInputError,
        match=r"^That series ends on Mon, Dec 14\. Pick a day on or before it\.$",
    ):
        await k.update(day("2026-12-03"), day="2026-12-20", repeat="daily")
    assert await k.all() == before


async def test_a_series_day_set_to_once_ends_the_series_before_it_and_leaves_a_one_off(
    k: Kitchen,
) -> None:
    rule_id, day = await _series(k, "weekly")
    out = await k.update(day("2026-11-26"), repeat="once")
    assert out is not None
    assert out.repeat == "once"
    assert (out.plan.recipe_id, out.plan.date, out.plan.slot, out.plan.servings) == (
        k.chili.id,
        "2026-11-26",
        "dinner",
        2,
    )
    assert out.plan.rule_id is None
    assert (out.created_plan_id, out.created_rule_id) == (out.plan.id, None)
    assert await k.store.list_rules(HH) == []
    old = await k.store.get_rule(HH, rule_id)
    assert old is not None
    assert old.ends_on == "2026-11-25"
    assert [(p.date, p.rule_id) for p in await k.all()] == [
        ("2026-11-12", rule_id),
        ("2026-11-19", rule_id),
        ("2026-11-26", None),
    ]


async def test_a_repeat_changed_mid_series_keeps_a_skipped_and_a_moved_day(
    k: Kitchen,
) -> None:
    rule_id, day = await _series(k, "weekly")
    await k.store.remove_plan(HH, day("2026-12-03"))
    await k.store.move_plan(HH, day("2026-12-17"), "2026-12-18", "dinner")
    out = await k.update(day("2026-11-26"), recipe_id=k.bowls.id, repeat="daily")
    assert out is not None
    assert out.plan.date == "2026-11-26"
    rule = await k.store.get_rule(HH, cast(str, out.plan.rule_id))
    assert rule is not None
    assert rule.skipped_on == ("2026-12-03", "2026-12-17")
    week = await k.all()
    bowls = [p.date for p in week if p.recipe_id == k.bowls.id]
    assert "2026-12-03" not in bowls
    assert "2026-12-17" not in bowls
    assert "2026-12-02" in bowls
    assert "2026-12-04" in bowls
    moved = next(p for p in week if p.date == "2026-12-18" and p.rule_id is None)
    assert moved.recipe_id == k.chili.id
    assert [p.date for p in week if p.rule_id == rule_id] == [
        "2026-11-12",
        "2026-11-19",
    ]
    old = await k.store.get_rule(HH, rule_id)
    assert old is not None
    assert "2026-12-03" in old.skipped_on


# ---- the Day picked with a repeat change is a day the old series skips


async def test_a_new_series_on_a_skipped_day_shows_that_day_and_keeps_later_skips(
    k: Kitchen,
) -> None:
    rule_id, day = await _series(k, "weekly")
    await k.store.remove_plan(HH, day("2026-11-26"))
    await k.store.remove_plan(HH, day("2026-12-03"))
    out = await k.update(day("2026-11-19"), day="2026-11-26", repeat="daily")
    assert out is not None
    assert (out.plan.date, out.plan.slot, out.plan.recipe_id) == (
        "2026-11-26",
        "dinner",
        k.chili.id,
    )
    rule = await k.store.get_rule(HH, cast(str, out.created_rule_id))
    assert rule is not None
    assert (rule.starts_on, rule.skipped_on) == ("2026-11-26", ("2026-12-03",))
    dates = _dates(await k.all())
    assert "2026-11-26" in dates
    assert "2026-12-03" not in dates
    old = await k.store.get_rule(HH, rule_id)
    assert old is not None
    assert old.ends_on == "2026-11-18"
    assert dates.count("2026-11-26") == 1


async def test_a_pick_days_repeat_naming_the_skipped_day_s_weekday_shows_that_day(
    k: Kitchen,
) -> None:
    _, day = await _series(k, "weekly")
    await k.store.remove_plan(HH, day("2026-11-26"))
    out = await k.update(
        day("2026-11-19"), day="2026-11-26", repeat="days", days=[4, 5]
    )
    assert out is not None
    assert (out.plan.date, out.repeat) == ("2026-11-26", "days")
    near = [d for d in _dates(await k.all()) if "2026-11-19" <= d <= "2026-11-30"]
    assert near == ["2026-11-26", "2026-11-27"]


async def test_a_day_moved_earlier_onto_a_skipped_day_is_planned_there(
    k: Kitchen,
) -> None:
    _, day = await _series(k, "weekly")
    await k.store.remove_plan(HH, day("2026-11-19"))
    out = await k.update(day("2026-11-26"), day="2026-11-19", repeat="daily")
    assert out is not None
    assert out.plan.date == "2026-11-19"
    rule = await k.store.get_rule(HH, cast(str, out.created_rule_id))
    assert rule is not None
    assert (rule.starts_on, rule.skipped_on) == ("2026-11-19", ())
    assert _dates(await k.all()).count("2026-11-19") == 1


async def test_an_old_series_that_also_ends_on_the_picked_day_is_not_refused(
    k: Kitchen,
) -> None:
    rule_id, day = await _series(k, "weekly")
    await k.store.remove_plan(HH, day("2026-11-26"))
    await k.store.end_rule_before(HH, rule_id, "2026-11-27")
    old = await k.store.get_rule(HH, rule_id)
    assert old is not None
    assert old.ends_on == "2026-11-26"
    out = await k.update(day("2026-11-19"), day="2026-11-26", repeat="daily")
    assert out is not None
    assert out.plan.date == "2026-11-26"
    rule = await k.store.get_rule(HH, cast(str, out.created_rule_id))
    assert rule is not None
    assert (rule.ends_on, rule.skipped_on) == ("2026-11-26", ())
    assert [d for d in _dates(await k.all()) if d >= "2026-11-19"] == ["2026-11-26"]


async def test_a_day_already_holding_a_one_off_of_the_same_recipe_and_meal_is_not_planned_twice(
    k: Kitchen,
) -> None:
    rule_id, day = await _series(k, "weekly")
    await k.store.remove_plan(HH, day("2026-11-26"))
    await k.store.move_plan(HH, day("2026-11-19"), "2026-11-26", "dinner")
    out = await k.update(day("2026-11-12"), day="2026-11-26", repeat="daily")
    assert out is not None
    assert (out.plan.date, out.plan.slot, out.plan.recipe_id) == (
        "2026-11-26",
        "dinner",
        k.chili.id,
    )
    assert out.plan.rule_id is None
    week = await k.all()
    there = [p for p in week if p.date == "2026-11-26" and p.recipe_id == k.chili.id]
    assert len(there) == 1
    assert there[0].rule_id is None
    assert any(
        p.date == "2026-11-27" and p.rule_id == out.created_rule_id for p in week
    )
    assert await k.store.get_rule(HH, rule_id) is None


# ---- days that have passed


async def _past_daily(k: Kitchen) -> tuple[str, Any]:
    """A daily series that began Thu 5 Nov, a week before TODAY."""
    return await _series(k, "daily", day="2026-11-05", today="2026-11-05")


async def test_a_repeat_changed_from_a_day_that_has_passed_is_refused_and_nothing_is_told(
    k: Kitchen,
) -> None:
    rule_id, day = await _past_daily(k)
    before = await k.all()
    rule = await k.store.get_rule(HH, rule_id)
    touched: list[service.PlanTouch] = []
    told: list[Any] = []

    async def before_write(touch: service.PlanTouch) -> None:
        touched.append(touch)

    async def notify(event: Any) -> None:
        told.append(event)

    for patch in (
        service.PlanPatch(repeat="weekly"),
        service.PlanPatch(day=TODAY, repeat="weekly"),
        service.PlanPatch(day="2026-11-14", repeat="weekdays"),
        service.PlanPatch(repeat="days", days=[1, 3]),
    ):
        with pytest.raises(
            service.PlanInputError,
            match=r"^That day has passed\. Change the repeat from today or a later day\.$",
        ):
            await _update(
                k, day("2026-11-08"), patch, before_write=before_write, notify=notify
            )
    assert (touched, told) == ([], [])
    assert await k.all() == before
    assert await k.store.get_rule(HH, rule_id) == rule
    assert [r.id for r in await k.store.list_rules(HH)] == [rule_id]


async def test_a_series_day_that_has_passed_set_to_once_is_refused_too(
    k: Kitchen,
) -> None:
    rule_id, day = await _past_daily(k)
    before = await k.all()
    rule = await k.store.get_rule(HH, rule_id)
    for patch in (
        service.PlanPatch(repeat="once"),
        service.PlanPatch(day=TODAY, repeat="once"),
        service.PlanPatch(day="2026-11-20", slot="lunch", repeat="once"),
    ):
        with pytest.raises(service.PlanInputError, match=r"^That day has passed\."):
            await _update(k, day("2026-11-05"), patch)
    assert await k.all() == before
    assert await k.store.get_rule(HH, rule_id) == rule
    assert [d for d in _dates(await k.all()) if d < TODAY] == [
        "2026-11-05",
        "2026-11-06",
        "2026-11-07",
        "2026-11-08",
        "2026-11-09",
        "2026-11-10",
        "2026-11-11",
    ]


async def test_a_one_off_on_a_day_that_has_passed_is_not_given_a_repeat(
    k: Kitchen,
) -> None:
    old = await k.store.add_plan(
        household_id=HH,
        recipe_id=k.chili.id,
        day="2026-11-09",
        slot="dinner",
        servings=2,
        member_ids=[],
        created_by=OWNER_ID,
    )
    assert old is not None
    before = await k.all()
    with pytest.raises(service.PlanInputError, match=r"^That day has passed\."):
        await k.update(old.id, day=TODAY, repeat="daily")
    with pytest.raises(service.PlanInputError, match=r"^That day has passed\."):
        await k.update(old.id, repeat="weekly")
    assert await k.all() == before
    assert await k.store.list_rules(HH) == []


async def test_a_passed_day_saved_as_it_is_is_no_change_and_today_still_takes_a_new_repeat(
    k: Kitchen,
) -> None:
    rule_id, day = await _past_daily(k)
    before = await k.all()
    first = await k.update(day("2026-11-08"))
    assert first is not None
    assert first.unchanged is True
    same = await k.update(day("2026-11-08"), repeat="daily")
    assert same is not None
    assert same.unchanged is True
    assert await k.all() == before
    out = await k.update(day(TODAY), repeat="weekly")
    assert out is not None
    assert out.unchanged is False
    assert out.plan.date == TODAY
    old = await k.store.get_rule(HH, rule_id)
    assert old is not None
    assert old.ends_on == "2026-11-11"
    after = [p for p in await k.all() if p.date < TODAY]
    assert _dates(after) == [d for d in _dates(before) if d < TODAY]
    assert all(p.rule_id == rule_id for p in after)


async def test_a_one_off_given_a_repeat_becomes_a_day_of_the_new_series_with_its_people(
    k: Kitchen,
) -> None:
    out0 = await k.plan(
        day="2026-11-13", servings=None, member_ids=[BOB], member_portions={BOB: 3}
    )
    assert out0 is not None
    one = out0.plan
    assert one.servings == 3
    out = await k.update(one.id, repeat="weekly")
    assert out is not None
    assert out.repeat == "weekly"
    new_rule_id = cast(str, out.plan.rule_id)
    assert out.plan.id == service.rule_entry_id(new_rule_id, "2026-11-13")
    assert (out.plan.servings, out.plan.member_ids) == (3, (BOB,))
    assert (out.created_plan_id, out.created_rule_id) == (None, new_rule_id)
    assert await k.store.get_plan(HH, one.id) is None
    assert _dates(await k.all())[:2] == ["2026-11-13", "2026-11-20"]
    again = await k.update(out.plan.id, slot="lunch")
    assert again is not None
    assert (again.plan.date, again.plan.rule_id) == ("2026-11-13", None)
    third = await k.update(
        service.rule_entry_id(new_rule_id, "2026-11-20"), repeat="daily"
    )
    assert third is not None
    assert third.repeat == "daily"


async def test_pick_days_need_weekdays_other_repeats_refuse_them_and_the_same_list_is_no_change(
    k: Kitchen,
) -> None:
    _, day = await _series(k, "weekly")
    with pytest.raises(service.PlanInputError):
        await k.update(day("2026-11-26"), repeat="days")
    with pytest.raises(
        service.PlanInputError, match=r"^Weekdays go with a repeat of days only\.$"
    ):
        await k.update(day("2026-11-26"), repeat="daily", days=[1])
    picked = await k.update(day("2026-11-26"), repeat="days", days=[4, 1])
    assert picked is not None
    assert (picked.repeat, picked.days) == ("days", (1, 4))
    same = await k.update(picked.plan.id, repeat="days", days=[1, 4])
    assert same is not None
    assert same.unchanged is True
    other = await k.update(picked.plan.id, repeat="days", days=[1, 4, 6])
    assert other is not None
    assert (other.unchanged, other.days) == (False, (1, 4, 6))


async def test_moving_onto_a_day_that_already_holds_the_recipe_writes_nothing_and_says_so(
    k: Kitchen,
) -> None:
    a = await _once(k, "2026-11-13")
    b = await _once(k, "2026-11-14")
    before = await k.all()
    out = await k.update(a.id, day="2026-11-14")
    assert out is not None
    assert (out.already_planned, out.plan.id) == (True, b.id)
    assert await k.all() == before


async def test_a_foreign_recipe_a_draft_a_past_day_and_servings_on_named_people_are_refused(
    k: Kitchen,
) -> None:
    one = await _once(k, "2026-11-13")
    draft = await service.create_recipe(
        k.db,
        household_id=HH,
        creator_id=OWNER_ID,
        name="Draft",
        yield_portions=2,
        verification="unverified",
    )
    before = await k.all()
    for patch, match in (
        ({"recipe_id": _UUID_NONE}, None),
        ({"recipe_id": draft.id}, None),
        ({"day": "2026-11-10"}, r"^Pick today or a later day\.$"),
        ({"slot": "brunch"}, None),
        ({"servings": 0}, None),
        ({"repeat": "monthly"}, None),
    ):
        with pytest.raises(service.PlanInputError, match=match):
            await k.update(one.id, **patch)
    named_out = await k.plan(
        day="2026-11-15", servings=None, member_ids=[BOB], member_portions={BOB: 2}
    )
    assert named_out is not None
    named = named_out.plan
    with_named = await k.all()
    with pytest.raises(service.PlanInputError, match="named people"):
        await k.update(named.id, servings=5)
    same = await k.update(named.id, servings=named.servings)
    assert same is not None
    assert same.unchanged is True
    assert len(with_named) == len(before) + 1
    assert await k.all() == with_named


async def test_a_rule_day_id_of_no_rule_is_none(k: Kitchen) -> None:
    assert (
        await k.update(service.rule_entry_id(_UUID_NONE, "2026-11-13"), servings=2)
        is None
    )


async def test_the_household_is_told_a_move_a_swap_and_a_new_repeat_but_not_servings(
    k: Kitchen,
) -> None:
    events: list[dict[str, Any]] = []

    async def notify(event: Any) -> None:
        p = event.payload
        events.append(
            {
                "change": p.get("change"),
                "recipe_name": p.get("recipeName"),
                "scope": p.get("scope"),
                "repeat": p.get("repeat"),
                "from_date": p.get("fromDate"),
            }
        )

    one = await _once(k, "2026-11-13")
    await _update(k, one.id, service.PlanPatch(servings=4), notify=notify)
    await _update(k, one.id, service.PlanPatch(), notify=notify)
    assert events == []
    await _update(k, one.id, service.PlanPatch(day="2026-11-14"), notify=notify)
    assert [(e["change"], e["recipe_name"], e["from_date"]) for e in events] == [
        ("moved", "Beef chili", "2026-11-13")
    ]
    events.clear()
    await _update(k, one.id, service.PlanPatch(recipe_id=k.bowls.id), notify=notify)
    assert [(e["change"], e["recipe_name"]) for e in events] == [
        ("unplanned", "Beef chili"),
        ("planned", "Burrito bowls"),
    ]
    events.clear()
    series = await k.plan(day="2026-11-16", servings=2, repeat="weekly")
    assert series is not None
    await _update(k, series.plan.id, service.PlanPatch(repeat="daily"), notify=notify)
    assert [(e["change"], e["scope"], e["repeat"]) for e in events] == [
        ("unplanned", "series", None),
        ("planned", None, "daily"),
    ]


async def test_when_the_new_series_clashes_the_error_names_the_recipe(
    k: Kitchen,
) -> None:
    _, day = await _series(k, "weekly")
    await k.plan(
        recipe_id=k.bowls.id,
        recipe_name=k.bowls.name,
        day=TODAY,
        servings=2,
        repeat="weekly",
    )
    with pytest.raises(service.PlanInputError, match="Burrito bowls"):
        await k.update(day("2026-11-26"), recipe_id=k.bowls.id, repeat="daily")


async def test_a_series_day_set_to_once_on_an_earlier_day_ends_the_series_before_the_edited_day(
    k: Kitchen,
) -> None:
    rule_id, day = await _series(k, "daily")
    out = await k.update(
        day("2026-11-15"), day="2026-11-13", slot="lunch", repeat="once"
    )
    assert out is not None
    assert out.repeat == "once"
    assert (out.plan.recipe_id, out.plan.date, out.plan.slot, out.plan.rule_id) == (
        k.chili.id,
        "2026-11-13",
        "lunch",
        None,
    )
    old = await k.store.get_rule(HH, rule_id)
    assert old is not None
    assert old.ends_on == "2026-11-14"
    assert [
        f"{p.date} {p.slot} {'series' if p.rule_id else 'one-off'}"
        for p in await k.all()
        if p.date <= "2026-11-16"
    ] == [
        "2026-11-12 dinner series",
        "2026-11-13 lunch one-off",
        "2026-11-13 dinner series",
        "2026-11-14 dinner series",
    ]


async def test_a_series_day_set_to_once_on_a_day_the_series_already_holds_changes_nothing(
    k: Kitchen,
) -> None:
    rule_id, day = await _series(k, "daily")
    before = await k.all()
    rule_before = await k.store.get_rule(HH, rule_id)
    out = await k.update(day("2026-11-15"), day="2026-11-13", repeat="once")
    assert out is not None
    assert (out.unchanged, out.already_planned) == (True, True)
    assert (out.created_plan_id, out.created_rule_id) == (None, None)
    assert (out.plan.date, out.plan.rule_id) == ("2026-11-13", rule_id)
    assert await k.all() == before
    assert await k.store.get_rule(HH, rule_id) == rule_before


# ---- when nothing of the old series is left before the change


async def test_a_repeat_changed_on_the_series_first_day_removes_the_old_series(
    k: Kitchen,
) -> None:
    rule_id, day = await _series(k, "weekly")
    out = await k.update(day("2026-11-12"), repeat="daily")
    assert out is not None
    assert out.repeat == "daily"
    assert await k.store.get_rule(HH, rule_id) is None
    assert [r.id for r in await k.store.list_rules(HH)] == [out.plan.rule_id]
    assert _dates(await k.all())[:3] == ["2026-11-12", "2026-11-13", "2026-11-14"]


async def test_a_series_first_day_set_to_once_removes_the_old_series_and_leaves_one_one_off(
    k: Kitchen,
) -> None:
    rule_id, day = await _series(k, "weekly")
    out = await k.update(day("2026-11-12"), repeat="once")
    assert out is not None
    assert out.repeat == "once"
    assert await k.store.get_rule(HH, rule_id) is None
    assert await k.store.list_rules(HH) == []
    assert [(p.date, p.rule_id) for p in await k.all()] == [("2026-11-12", None)]


async def test_the_old_series_is_removed_when_every_day_before_the_change_is_off_it(
    k: Kitchen,
) -> None:
    mondays = await k.plan(day=TODAY, servings=2, repeat="days", days=[1])
    assert mondays is not None
    assert mondays.plan.date == "2026-11-16"
    out = await k.update(mondays.plan.id, repeat="daily")
    assert out is not None
    assert await k.store.get_rule(HH, cast(str, mondays.plan.rule_id)) is None
    assert out.plan.rule_id != mondays.plan.rule_id
    for rule in await k.store.list_rules(HH):
        await k.store.remove_rule(HH, rule.id)

    skipped_id, skipped = await _series(k, "weekly")
    await k.store.remove_plan(HH, skipped("2026-11-12"))
    await k.update(skipped("2026-11-19"), repeat="daily")
    assert await k.store.get_rule(HH, skipped_id) is None
    for rule in await k.store.list_rules(HH):
        await k.store.remove_rule(HH, rule.id)

    moved_id, moved = await _series(k, "weekly")
    await k.store.move_plan(HH, moved("2026-11-12"), "2026-11-14", "dinner")
    await k.update(moved("2026-11-19"), repeat="daily")
    assert await k.store.get_rule(HH, moved_id) is None
    on = [p for p in await k.all() if p.date == "2026-11-14" and p.rule_id is None]
    assert len(on) == 1


async def test_a_series_with_a_day_before_the_change_is_ended_not_removed(
    k: Kitchen,
) -> None:
    rule_id, day = await _series(k, "weekly")
    await k.update(day("2026-11-19"), repeat="daily")
    old = await k.store.get_rule(HH, rule_id)
    assert old is not None
    assert old.ends_on == "2026-11-18"


# ---- what the change touches is told before it is written


async def test_a_one_off_edited_replaced_or_given_a_repeat_is_told_before_it_is_written(
    k: Kitchen,
) -> None:
    touches: list[service.PlanTouch] = []

    async def before_write(touch: service.PlanTouch) -> None:
        touches.append(touch)

    one = await _once(k, "2026-11-13")
    await _update(k, one.id, service.PlanPatch(slot="lunch"), before_write=before_write)
    assert touches == [service.PlanTouch(None, (one.id, "updated"))]
    touches.clear()
    swapped = await _update(
        k, one.id, service.PlanPatch(recipe_id=k.bowls.id), before_write=before_write
    )
    assert swapped is not None
    assert touches == [service.PlanTouch(None, (one.id, "deleted"))]
    touches.clear()
    await _update(
        k,
        swapped.plan.id,
        service.PlanPatch(repeat="weekly"),
        before_write=before_write,
    )
    assert touches == [service.PlanTouch(None, (swapped.plan.id, "deleted"))]
    assert len(await k.store.list_rules(HH)) == 1


async def test_a_series_change_is_told_before_it_is_written_and_nothing_when_nothing_changes(
    k: Kitchen,
) -> None:
    rule_id, day = await _series(k, "weekly")
    touches: list[service.PlanTouch] = []
    seen: list[str | None] = []

    async def before_write(touch: service.PlanTouch) -> None:
        touches.append(touch)
        rule = await k.store.get_rule(HH, rule_id)
        seen.append(None if rule is None else rule.ends_on)

    await _update(
        k, day("2026-11-19"), service.PlanPatch(servings=3), before_write=before_write
    )
    assert touches == [service.PlanTouch((rule_id, "updated"), None)]
    touches.clear()
    await _update(
        k,
        day("2026-11-26"),
        service.PlanPatch(repeat="daily"),
        before_write=before_write,
    )
    assert touches == [service.PlanTouch((rule_id, "updated"), None)]
    assert seen[-1] is None
    touches.clear()
    await _update(
        k,
        day("2026-11-12"),
        service.PlanPatch(repeat="once"),
        before_write=before_write,
    )
    assert touches == [service.PlanTouch((rule_id, "deleted"), None)]
    touches.clear()
    one = await _once(k, "2026-11-14", recipe_id=k.bowls.id, recipe_name=k.bowls.name)
    await _update(k, one.id, service.PlanPatch(), before_write=before_write)
    await _once(
        k, "2026-11-15", recipe_id=k.bowls.id, recipe_name=k.bowls.name, slot="lunch"
    )
    await _update(
        k,
        one.id,
        service.PlanPatch(day="2026-11-15", slot="lunch"),
        before_write=before_write,
    )
    assert touches == []


async def test_the_old_recipe_s_name_is_read_before_the_transaction_or_taken_from_the_caller(
    k: Kitchen,
) -> None:
    one = await _once(k, "2026-11-13")
    inside = False

    async def transaction(fn: Any) -> Any:
        nonlocal inside
        inside = True
        try:
            return await fn()
        finally:
            inside = False

    reads: list[tuple[str, bool]] = []

    class _Reading(service.Db):
        async def get_recipe(self, household_id: str, recipe_id: str) -> Any:
            reads.append((recipe_id, inside))
            return await super().get_recipe(household_id, recipe_id)

    names: list[Any] = []

    async def notify(event: Any) -> None:
        names.append(event.payload.get("recipeName"))

    db = _Reading(OWNER)

    async def update(patch: service.PlanPatch, **extra: Any) -> None:
        await service.update_planned_recipe(
            k.store,
            db,
            HH,
            one.id,
            patch,
            today=TODAY,
            notify=notify,
            transaction=transaction,
            **extra,
        )

    await update(service.PlanPatch(day="2026-11-14"))
    assert reads == [(k.chili.id, False)]
    assert names == ["Beef chili"]
    reads.clear()
    names.clear()
    await update(
        service.PlanPatch(day="2026-11-15"), recipe_name="Chili from the caller"
    )
    assert reads == []
    assert names == ["Chili from the caller"]
    reads.clear()
    await update(service.PlanPatch(recipe_id=k.bowls.id))
    assert [i for r, i in reads if r == k.chili.id] == [False]


# d3bb0311 plan.test.ts "a repeating plan and the plan notices".


async def _omelette_series(k: Kitchen) -> str:
    await service.add_ingredient_by_id(
        k.db, HH, k.chili.id, EGGS, amount=4, unit="each"
    )
    rule = await k.store.add_rule(
        household_id=HH,
        recipe_id=k.chili.id,
        slot="dinner",
        servings=2,
        starts_on="2026-11-13",
        repeat="weekly",
    )
    assert rule is not None
    return rule.id


async def _open_plan_notices(today: str = TODAY) -> list[str | None]:
    return [
        n.subject_id
        for n in await service.open_plan_notices(OWNER, HH, today)
        if n.code == "plan.missing_ingredient"
    ]


async def test_a_repeat_with_no_stored_plan_raises_the_missing_food_notice_and_the_tap_lists_it(
    k: Kitchen, kitchen: RealDb
) -> None:
    from foodable_api.domains.notices import service as notices

    await _omelette_series(k)
    assert await k.store.list_plans(HH, TODAY, TODAY) == []
    assert await _open_plan_notices() == [EGGS]
    acted = await notices.act_on_notice(
        OWNER,
        HH,
        "plan.missing_ingredient",
        EGGS,
        notices.HouseholdClock(TODAY, "UTC"),
    )
    assert (acted.status, acted.name) == ("added", "Eggs")
    assert kitchen.rows(
        "select food_id::text, source from public.grocery_lines order by created_at"
    ) == [(EGGS, "plan")]


async def test_ending_the_series_before_the_notice_window_clears_the_notice(
    k: Kitchen,
) -> None:
    rule_id = await _omelette_series(k)
    assert await _open_plan_notices() == [EGGS]
    await k.store.end_rule_before(HH, rule_id, "2026-11-13")
    assert await _open_plan_notices() == []


# ----------------------------------------------------------------------------
# A person's version of a recipe, written and cleared against the real database,
# ported from d3bb0311's recipe-variants.test.ts "setRecipeVariant and
# clearRecipeVariant" and "a swapped food keeps its unit" (which ran on the memory
# stores).
# ----------------------------------------------------------------------------


@dataclass
class Mac:
    db: service.Db
    recipe_id: str
    pasta: service.Ingredient
    milk: service.Ingredient
    salt: service.Ingredient

    async def set(self, **args: Any) -> service.Override:
        args.setdefault("user_id", ALICE)
        return await service.set_recipe_variant(
            self.db, household_id=HH, recipe_id=self.recipe_id, **args
        )

    async def clear(self, **args: Any) -> int:
        args.setdefault("user_id", ALICE)
        return await service.clear_recipe_variant(
            self.db, household_id=HH, recipe_id=self.recipe_id, **args
        )

    async def rows(self) -> list[service.Override]:
        return await self.db.list_overrides(HH, self.recipe_id)


@pytest.fixture
async def mac(kitchen: RealDb) -> Mac:
    db = service.Db(OWNER)
    made = await service.create_recipe(
        db, household_id=HH, creator_id=ALICE, name="Mac", yield_portions=4
    )
    pasta = await service.add_ingredient_by_id(
        db, HH, made.id, FLOUR, amount=400, unit="g"
    )
    milk = await service.add_ingredient_by_id(
        db, HH, made.id, MILK, amount=200, unit="ml"
    )
    salt = await service.add_manual_ingredient(db, HH, made.id, "Salt")
    return Mac(db, made.id, pasta, milk, salt)


async def test_one_change_is_set_replaced_and_cleared_and_the_base_is_untouched(
    mac: Mac,
) -> None:
    await mac.set(action="amount", ingredient_id=mac.milk.id, amount=50, unit="ml")
    await mac.set(action="amount", ingredient_id=mac.milk.id, amount=75, unit="ml")
    rows = await mac.rows()
    assert [(r.amount, r.unit, r.user_id) for r in rows] == [(75, "ml", ALICE)]
    base = await mac.db.list_ingredients(HH, mac.recipe_id)
    assert next(i.quantity for i in base if i.id == mac.milk.id) == mac.milk.quantity
    assert await mac.clear(ingredient_id=mac.milk.id) == 1
    assert await mac.rows() == []


async def test_clearing_with_no_ingredient_takes_the_person_s_whole_version_only(
    mac: Mac,
) -> None:
    for user in (ALICE, BOB):
        await mac.set(user_id=user, action="remove", ingredient_id=mac.milk.id)
        await mac.set(user_id=user, action="add", food_id=EGGS, amount=2, unit="each")
    assert await mac.clear() == 2
    assert [r.user_id for r in await mac.rows()] == [BOB, BOB]


async def test_clearing_one_change_leaves_the_person_s_other_changes(
    mac: Mac,
) -> None:
    await mac.set(action="amount", ingredient_id=mac.milk.id, amount=50, unit="ml")
    await mac.set(action="remove", ingredient_id=mac.pasta.id)
    assert await mac.clear(ingredient_id=mac.milk.id) == 1
    assert [r.ingredient_id for r in await mac.rows()] == [mac.pasta.id]


async def test_an_added_line_is_cleared_by_its_own_id(mac: Mac) -> None:
    added = await mac.set(action="add", food_id=EGGS, amount=2, unit="each")
    assert added.display_name == "Eggs"
    assert await mac.clear(ingredient_id=added.id) == 1


async def test_a_blank_ingredient_id_clears_nothing_and_leaving_it_out_clears_all(
    mac: Mac,
) -> None:
    await mac.set(action="remove", ingredient_id=mac.milk.id)
    with pytest.raises(service.RecipeInputError, match=r"Name the change to clear"):
        await mac.clear(ingredient_id="  ")
    assert len(await mac.rows()) == 1
    assert await mac.clear() == 1


async def test_an_unknown_ingredient_a_missing_food_a_bad_amount_and_a_base_add_are_refused(
    mac: Mac,
) -> None:
    refusals: list[dict[str, Any]] = [
        {"action": "remove", "ingredient_id": "00000000-0000-4000-8000-0000000000ee"},
        {"action": "food", "ingredient_id": mac.milk.id},
        {
            "action": "food",
            "ingredient_id": mac.milk.id,
            "food_id": "00000000-0000-4000-8000-0000000000ee",
        },
        {"action": "amount", "ingredient_id": mac.milk.id, "amount": -1, "unit": "ml"},
        {
            "action": "add",
            "ingredient_id": mac.milk.id,
            "food_id": EGGS,
            "amount": 1,
            "unit": "each",
        },
    ]
    for args in refusals:
        with pytest.raises(service.RecipeInputError):
            await mac.set(**args)
    assert await mac.rows() == []


async def test_a_supply_is_refused_in_a_version_as_the_base_refuses_it(
    mac: Mac,
) -> None:
    with pytest.raises(
        service.RecipeInputError, match=r"That catalog item is a supply."
    ):
        await mac.set(user_id=BOB, action="add", food_id=ROLL, amount=1, unit="each")
    with pytest.raises(
        service.RecipeInputError, match=r"That catalog item is a supply."
    ):
        await mac.set(
            user_id=BOB, action="food", ingredient_id=mac.pasta.id, food_id=ROLL
        )
    assert await mac.rows() == []


async def test_an_amount_with_no_unit_on_a_swap_with_no_base_unit_is_refused(
    mac: Mac,
) -> None:
    # Salt has no amount and no unit on the base: a swap with an amount and no
    # unit has no unit to fall back on.
    with pytest.raises(service.RecipeInputError, match=r"Give a unit with the amount."):
        await mac.set(
            user_id=BOB,
            action="food",
            ingredient_id=mac.salt.id,
            food_id=EGGS,
            amount=2,
        )
    assert await mac.rows() == []


async def test_an_amount_with_no_unit_on_a_swap_is_saved_in_the_base_s_unit(
    mac: Mac,
) -> None:
    swapped = await mac.set(
        user_id=BOB, action="food", ingredient_id=mac.pasta.id, food_id=EGGS, amount=300
    )
    assert (swapped.food_id, swapped.amount, swapped.unit) == (EGGS, 300, "g")


# ----------------------------------------------------------------------------
# A real imported page through the import and the step-mention check, ported
# from d3bb0311's recipe-mentions.test.ts "findMissingMentions on a real imported
# page" (the page parse moved to the api).
# ----------------------------------------------------------------------------


PAGE = (
    Path(__file__).resolve().parents[5]
    / "apps/web/src/view/lib/fixtures/recipe-pages/pad-see-ew.html"
)


def test_pad_see_ew_s_steps_scramble_an_egg_the_ingredients_never_list() -> None:
    found = service.read_recipe_jsonld(PAGE.read_text())
    assert found is not None
    prepared = service.prepare_imported_recipe(
        name=found.name,
        fallback_name="Recipe",
        yield_portions=found.yield_portions,
        steps=found.instructions,
        prep_minutes=found.prep_minutes,
        cook_minutes=found.cook_minutes,
        parsed=service.parse_ingredient_lines(found.ingredients),
    )
    warnings = service.find_missing_mentions(
        prepared.instructions,
        [service.MentionIngredient(name=item.name) for item in prepared.items],
        [],
    )
    [egg] = warnings
    assert (egg.key, egg.food, egg.note, egg.amount) == (
        "egg",
        "egg",
        "lightly beaten",
        None,
    )
    assert "lightly beaten egg" in egg.excerpt
    assert egg.message == "The steps mention egg, which isn't an ingredient."


# ----------------------------------------------------------------------------
# The week's missing foods picked and put on the grocery list, ported from
# d3bb0311's plan-week.test.ts "pickMissingLines", "addMissingToGroceries" and
# "grocery line source plan" (the add ran on the memory stores; here it runs on
# the real database).
# ----------------------------------------------------------------------------


def _missing(food_id: str | None, name: str | None = None) -> service.PlanMissingLine:
    return service.PlanMissingLine(
        food_id=food_id,
        display_name=name or food_id or "Nothing",
        need=None,
        have=None,
        missing=None,
        unknown=False,
        unmeasured=False,
        needed_by=[],
    )


_PICK = [_missing("a"), _missing("b"), _missing(None), _missing("c")]


def _ids(lines: list[service.PlanMissingLine]) -> list[str | None]:
    return [ln.food_id for ln in lines]


def test_no_choice_picks_every_missing_line() -> None:
    assert service.pick_missing_lines(_PICK, None) == _PICK


def test_a_choice_keeps_those_foods_in_the_lines_order_and_ignores_unknown_ids() -> (
    None
):
    assert _ids(service.pick_missing_lines(_PICK, ["c", "nope", "a"])) == ["a", "c"]


def test_a_food_on_two_lines_is_picked_as_a_whole() -> None:
    two = [_missing("flour"), _missing("eggs"), _missing("flour")]
    assert _ids(service.pick_missing_lines(two, ["flour"])) == ["flour", "flour"]
    assert len(service.pick_missing_lines(two, ["eggs"])) == 1


def test_a_picked_id_matches_whatever_its_case() -> None:
    food = "0b9a4c1e-2f3d-4a5b-8c6d-7e8f9a0b1c2d"
    assert len(service.pick_missing_lines([_missing(food)], [food.upper()])) == 1
    assert len(service.pick_missing_lines([_missing(food.upper())], [food])) == 1


def test_an_empty_choice_picks_nothing_and_a_line_with_no_food_is_never_picked() -> (
    None
):
    assert service.pick_missing_lines(_PICK, []) == []
    assert len(service.pick_missing_lines(_PICK, ["a", "b", "c"])) == 3


SALT = "00000000-0000-4000-8000-060000000031"
WEEK_DAY = "2026-11-12"


def _week_plan(servings: float = 1) -> RecipePlan:
    return RecipePlan(
        id="p",
        household_id=HOUSEHOLD_ID,
        recipe_id="p",
        date=WEEK_DAY,
        slot="dinner",
        servings=servings,
        member_ids=(),
        created_by=None,
        created_at="2026-11-01T10:00:00+00:00",
    )


def _needs(
    yield_portions: float, *lines: tuple[str, str | None, float | None, str]
) -> service.PlanRecipe:
    return service.PlanRecipe(
        id="p",
        name="P",
        yield_portions=yield_portions,
        ingredients=[
            service.NeedLine(
                name, food, None if amount is None else Quantity(amount, unit)
            )
            for name, food, amount, unit in lines
        ],
    )


def _week_missing(
    recipe: service.PlanRecipe,
    stock: list[service.StockRow] | None = None,
    servings: float = 1,
) -> list[service.PlanMissingLine]:
    return service.missing_for_plan(
        [_week_plan(servings)], [recipe], stock or [], date_from=WEEK_DAY, days=7
    )


def test_counted_stock_that_falls_short_beside_uncountable_stock_is_unknown_with_the_full_need() -> (
    None
):
    lines = _week_missing(
        _needs(1, ("Eggs", EGGS, 200, "g")),
        [
            service.StockRow(Quantity(100, "g"), EGGS),
            service.StockRow(Quantity(2, "each"), EGGS),
        ],
    )
    assert len(lines) == 1
    line = lines[0]
    assert (line.unknown, line.have, line.missing) == (
        True,
        Quantity(100, "g"),
        Quantity(200, "g"),
    )
    assert "the full 200 g" in service.unknown_missing_notice(line, line.missing)
    assert "the full amount" in service.unknown_missing_notice(line, None)


async def _add_missing(
    lines: list[service.PlanMissingLine], store_id: str | None = None
) -> service.MissingAdded:
    return await service.add_missing_to_groceries(
        OWNER, HOUSEHOLD_ID, lines, store_id=store_id
    )


def _listed(real: RealDb) -> list[tuple[Any, ...]]:
    return real.rows(
        "select display_name, amount::float, unit, checked, store_id::text "
        "from public.grocery_lines order by created_at, display_name"
    )


async def _list_by_hand(
    food_id: str, amount: float, unit: str, *, checked: bool = False
) -> str:
    from foodable_api.domains.kitchen import service as kitchen_service

    added = await kitchen_service.add_line(
        OWNER,
        HOUSEHOLD_ID,
        kind="food",
        food_id=food_id,
        amount=amount,
        unit=unit,
        store_id=STORE,
    )
    if checked:
        from foodable_api.core.db import run as run_tx

        async with run_tx(OWNER) as tx:
            await tx.execute(
                "update public.grocery_lines set checked = true where id = %s",
                (added.line.id,),
            )
    return added.line.id


@pytest.fixture
def week(kitchen: RealDb) -> RealDb:
    kitchen.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "default_unit) values (%s, %s, 'food', 'Salt', 'salt', 'g')",
        (SALT, HOUSEHOLD_ID),
    )
    return kitchen


async def test_each_missing_food_is_added_with_source_plan_and_the_missing_amount(
    week: RealDb,
) -> None:
    lines = _week_missing(
        _needs(2, ("Flour", FLOUR, 250, "g"), ("Eggs", EGGS, 3, "each")),
        [service.StockRow(Quantity(100, "g"), FLOUR)],
        servings=2,
    )
    result = await _add_missing(lines, STORE)
    assert sorted(
        (ln.display_name, ln.amount, ln.unit, ln.source) for ln in result.added
    ) == [("Eggs", 3, "each", "plan"), ("Flour", 150, "g", "plan")]
    assert (result.on_list, result.unknown, result.skipped) == ([], [], [])
    assert {row[4] for row in _listed(week)} == {STORE}


async def test_a_food_already_on_the_list_unchecked_is_left_but_not_a_checked_one(
    week: RealDb,
) -> None:
    lines = _week_missing(
        _needs(1, ("Flour", FLOUR, 250, "g"), ("Eggs", EGGS, 3, "each"))
    )
    first = await _add_missing(lines, STORE)
    assert len(first.added) == 2
    again = await _add_missing(lines, STORE)
    assert again.added == []
    assert sorted(existing.display_name for _, existing in again.on_list) == [
        "Eggs",
        "Flour",
    ]
    assert len(_listed(week)) == 2
    flour = next(ln for ln in first.added if ln.display_name == "Flour")
    week.execute(
        "update public.grocery_lines set checked = true where id = %s", (flour.id,)
    )
    third = await _add_missing(lines, STORE)
    assert [ln.display_name for ln in third.added] == ["Flour"]


async def test_a_product_already_listed_stands_for_its_plain_food(week: RealDb) -> None:
    king = "00000000-0000-4000-8000-060000000032"
    week.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "brand, default_unit, generic_food_id) values "
        "(%s, %s, 'food', 'Flour', 'flour', 'King', 'g', %s)",
        (king, HOUSEHOLD_ID, FLOUR),
    )
    await _list_by_hand(king, 100, "g")
    result = await _add_missing(_week_missing(_needs(1, ("Flour", FLOUR, 100, "g"))))
    assert result.added == []
    assert len(result.on_list) == 1


async def test_a_listed_line_in_the_same_kind_of_unit_is_taken_off_what_is_added(
    week: RealDb,
) -> None:
    manual = await _list_by_hand(MILK, 1, "cup")
    result = await _add_missing(_week_missing(_needs(1, ("Milk", MILK, 3, "cup"))))
    assert [(ln.amount, ln.unit) for ln in result.added] == [(2, "cup")]
    assert [existing[0].id for _, _, existing in result.also_on_list] == [manual]
    assert result.on_list == []


async def test_a_listed_line_in_a_unit_that_cannot_be_compared_adds_the_full_amount(
    week: RealDb,
) -> None:
    manual = await _list_by_hand(FLOUR, 1, "cup")
    result = await _add_missing(_week_missing(_needs(1, ("Flour", FLOUR, 250, "g"))))
    assert [(ln.amount, ln.unit) for ln in result.added] == [(250, "g")]
    assert [[ln.id for ln in existing] for _, _, existing in result.also_on_list] == [
        [manual]
    ]


@pytest.mark.parametrize("checked", [False, True])
async def test_an_unmeasured_ingredient_is_left_off_when_its_food_is_listed(
    week: RealDb, checked: bool
) -> None:
    await _list_by_hand(SALT, 1, "g", checked=checked)
    result = await _add_missing(_week_missing(_needs(1, ("Salt", SALT, None, "g"))))
    assert result.added == []
    assert len(result.on_list) == 1


async def test_an_unknown_line_is_added_at_the_recipe_s_amount_with_a_notice_and_a_note(
    week: RealDb,
) -> None:
    lines = _week_missing(
        _needs(1, ("Flour", FLOUR, 2, "cup")),
        [service.StockRow(Quantity(500, "g"), FLOUR)],
    )
    result = await _add_missing(lines)
    assert [(ln.amount, ln.unit) for ln in result.added] == [(2, "cup")]
    assert [(line, notice) for line, notice in result.unknown] == [
        (lines[0], service.unknown_missing_notice(lines[0], Quantity(2, "cup")))
    ]
    assert "Flour" in result.unknown[0][1]
    assert "2 cup" in result.unknown[0][1]
    assert result.added[0].note == service.PLAN_UNKNOWN_LINE_NOTE
    assert week.scalar("select note from public.grocery_lines") == (
        service.PLAN_UNKNOWN_LINE_NOTE
    )


async def test_an_ingredient_with_no_amount_is_added_as_to_taste(week: RealDb) -> None:
    result = await _add_missing(_week_missing(_needs(1, ("Salt", SALT, None, "g"))))
    assert [(ln.display_name, ln.source, ln.note) for ln in result.added] == [
        ("Salt", "plan", "to taste")
    ]


async def test_a_line_with_no_food_is_skipped_and_the_rest_still_go_on(
    week: RealDb,
) -> None:
    lines = _week_missing(
        _needs(1, ("Mystery", None, 1, "each"), ("Flour", FLOUR, 100, "g"))
    )
    result = await _add_missing(lines)
    assert [line.display_name for line, _ in result.skipped] == ["Mystery"]
    assert [ln.display_name for ln in result.added] == ["Flour"]


async def test_the_missing_foods_need_a_store_to_go_to(week: RealDb) -> None:
    week.execute("delete from public.grocery_stores where household_id = %s", (HH,))
    with pytest.raises(Exception, match=r"Add a store first\."):
        await _add_missing(_week_missing(_needs(1, ("Flour", FLOUR, 1, "g"))))


async def test_a_plan_line_names_no_fridge_item(week: RealDb) -> None:
    await _add_missing(_week_missing(_needs(1, ("Flour", FLOUR, 1, "g"))))
    assert week.rows(
        "select source, source_fridge_item_id from public.grocery_lines"
    ) == [("plan", None)]


# ----------------------------------------------------------------------------
# The portable recipe document a share link serves, ported from d3bb0311's
# sharing-document.test.ts "recipeShareDocument", "unit factors in a document",
# "control characters in a document" and "nutrition basis in a document" (the
# parser's own cases are held to TypeScript in DOCUMENTS above).
# ----------------------------------------------------------------------------

SHARE_HH = "11111111-1111-4111-8111-111111111111"
SHARE_USER = "33333333-3333-4333-8333-333333333333"
SHARE_FOOD = "44444444-4444-4444-8444-444444444444"
SHARE_RECIPE = "55555555-5555-4555-8555-555555555555"
SHARE_LINE = "66666666-6666-4666-8666-666666666666"


def _share_recipe(**over: Any) -> Recipe:
    base = Recipe(
        id=SHARE_RECIPE,
        household_id=SHARE_HH,
        creator_id=SHARE_USER,
        name="Lentil soup",
        yield_portions=4,
        instructions="1. Rinse.\n2. Simmer.",
        source_url="https://secret-source.leak-check.test/recipe",
        tags=("dinner", "soup"),
        notes="NOTES-7731-do-not-share",
        prep_minutes=10,
        cook_minutes=30,
        verification="verified",
        draft_expires_at=None,
        updated_at="2026-11-12T12:00:00.000Z",
    )
    return dataclasses.replace(base, **over)


def _share_line(**over: Any) -> Ingredient:
    base = Ingredient(
        id=SHARE_LINE,
        household_id=SHARE_HH,
        recipe_id=SHARE_RECIPE,
        display_name="Red lentils",
        quantity=Quantity(300, "g"),
        food_id=SHARE_FOOD,
        sort_order=0,
        note="LINENOTE-4419-do-not-share",
    )
    return dataclasses.replace(base, **over)


def _share_food(**over: Any) -> Food:
    base = Food(
        id=SHARE_FOOD,
        household_id=SHARE_HH,
        kind="food",
        name="Red lentils",
        normalized_name="red lentils",
        brand="BRAND-9921-do-not-share",
        grams_per_ml=0.85,
        calories=352,
        protein_g=24.6,
        carbs_g=63,
        fiber_g=10.7,
        sugar_g=2,
        saturated_fat_g=0.4,
        nutrition_source="manual",
        off_source_id="OFF-BARCODE-3017620422003",
        created_by=SHARE_USER,
    )
    return dataclasses.replace(base, **over)


def _build(
    recipe: Recipe, lines: list[Ingredient], *foods: Food, **kw: Any
) -> dict[str, Any] | None:
    return service.recipe_share_document(recipe, lines, {f.id: f for f in foods}, **kw)


def _parse_back(doc: dict[str, Any] | None) -> dict[str, Any]:
    assert doc is not None
    return service.parse_share_document(json.dumps(doc, ensure_ascii=False))


_NULL_FOOD = dict.fromkeys(
    ["calories", "protein_g", "carbs_g", "fat_g", "fiber_g", "sugar_g",
     "saturated_fat_g", "alcohol_g", "caffeine_mg", "grams_per_ml", "grams_per_each"]
)  # fmt: skip


def test_the_document_holds_per_100_g_nutrition_and_unit_factors() -> None:
    assert _build(_share_recipe(), [_share_line()], _share_food()) == {
        "version": 1,
        "name": "Lentil soup",
        "portions": 4,
        "instructions": "1. Rinse.\n2. Simmer.",
        "tags": ["dinner", "soup"],
        "ingredients": [
            {
                "food_name": "Red lentils",
                "amount": 300,
                "unit": "g",
                "food": {
                    "calories": 352,
                    "protein_g": 24.6,
                    "carbs_g": 63,
                    "fat_g": None,
                    "fiber_g": 10.7,
                    "sugar_g": 2,
                    "saturated_fat_g": 0.4,
                    "alcohol_g": None,
                    "caffeine_mg": None,
                    "grams_per_ml": 0.85,
                    "grams_per_each": None,
                },
            }
        ],
    }


def test_a_built_document_reads_back_the_same() -> None:
    doc = _build(
        _share_recipe(),
        [
            _share_line(sort_order=1),
            _share_line(
                id="77777777-7777-4777-8777-777777777777",
                display_name="Salt",
                quantity=None,
                food_id=None,
                sort_order=0,
            ),
        ],
        _share_food(),
    )
    assert _parse_back(doc) == doc


def test_the_document_carries_no_id_member_note_source_brand_or_barcode() -> None:
    text = json.dumps(_build(_share_recipe(), [_share_line()], _share_food()))
    for secret in (SHARE_HH, SHARE_USER, SHARE_FOOD, SHARE_RECIPE, SHARE_LINE,
                   "NOTES-7731", "LINENOTE-4419", "secret-source", "BRAND-9921",
                   "OFF-BARCODE"):  # fmt: skip
        assert secret not in text


def test_unknown_nutrition_stays_none_never_zero() -> None:
    food = _share_food(
        calories=None, protein_g=None, carbs_g=None, fiber_g=None, sugar_g=None,
        saturated_fat_g=None, grams_per_ml=None,
    )  # fmt: skip
    doc = _build(_share_recipe(), [_share_line()], food)
    assert doc is not None
    assert doc["ingredients"][0]["food"] == _NULL_FOOD


def test_a_line_with_no_food_or_an_unknown_one_ships_its_own_name_and_no_nutrition() -> (
    None
):
    doc = _build(
        _share_recipe(),
        [
            _share_line(food_id=None, display_name="Salt"),
            _share_line(food_id=service.new_id(), display_name="Pepper", sort_order=1),
        ],
    )
    assert doc is not None
    assert [i["food_name"] for i in doc["ingredients"]] == ["Salt", "Pepper"]
    assert [i["food"] for i in doc["ingredients"]] == [_NULL_FOOD, _NULL_FOOD]


def test_the_food_s_own_name_is_shared_in_sort_order_and_to_taste_has_no_amount() -> (
    None
):
    doc = _build(
        _share_recipe(),
        [
            _share_line(display_name="lentils (rinsed)", sort_order=2),
            _share_line(
                id="77777777-7777-4777-8777-777777777777",
                food_id=None,
                display_name="Salt",
                quantity=None,
                sort_order=1,
            ),
        ],
        _share_food(),
    )
    assert doc is not None
    assert [i["food_name"] for i in doc["ingredients"]] == ["Salt", "Red lentils"]
    assert (doc["ingredients"][0]["amount"], doc["ingredients"][0]["unit"]) == (
        None,
        None,
    )


def test_no_instructions_stay_none() -> None:
    doc = _build(_share_recipe(instructions=None), [])
    assert doc is not None
    assert (doc["instructions"], doc["ingredients"]) == (None, [])


def test_a_recipe_outside_the_bounds_has_no_document() -> None:
    assert _build(_share_recipe(name="x" * 201), []) is None
    assert _build(_share_recipe(instructions="x" * 20_001), []) is None
    many = [_share_line(id=service.new_id(), sort_order=i) for i in range(201)]
    assert _build(_share_recipe(), many, _share_food()) is None
    assert (
        _build(_share_recipe(), [_share_line(display_name="y" * 201, food_id=None)])
        is None
    )


def test_the_widest_in_bounds_document_stays_under_the_size_cap() -> None:
    def wide(n: int) -> str:
        return "\U0001f600" * (n // 2)

    big_number = 999999.123456789
    big = _share_food(
        name=wide(service._DOC_FOOD_NAME),  # pyright: ignore[reportPrivateUsage]
        **dict.fromkeys(
            ["calories", "protein_g", "carbs_g", "fat_g", "fiber_g", "sugar_g",
             "saturated_fat_g", "alcohol_g", "caffeine_mg", "grams_per_ml",
             "grams_per_each"],
            big_number,
        ),
    )  # fmt: skip
    lines = [
        _share_line(
            id=service.new_id(),
            quantity=Quantity(1234567.123456789, "u" * 16),
            sort_order=i,
        )
        for i in range(200)
    ]
    doc = _build(
        _share_recipe(
            name=wide(200),
            instructions="漢" * 20_000,
            tags=tuple(f"{i}".ljust(40, "é") for i in range(20)),
        ),
        lines,
        big,
    )
    assert doc is not None
    text = json.dumps(doc, ensure_ascii=False, separators=(",", ":"))
    assert len(text.encode("utf-8")) < service.SHARE_DOCUMENT_MAX_BYTES
    assert service.parse_share_document(text) == doc


def test_every_field_padded_with_control_characters_gets_no_document() -> None:
    ctl = "\u0001"
    big = _share_food(name=ctl * 100)
    lines = [
        _share_line(
            id=service.new_id(),
            quantity=Quantity(1234567.123456789, ctl * 16),
            sort_order=i,
        )
        for i in range(200)
    ]
    source = _share_recipe(
        name=ctl * 200,
        instructions=ctl * 20_000,
        tags=tuple(ctl * 40 for _ in range(20)),
    )
    assert _build(source, lines, big) is None
    nutrition = dict.fromkeys(_NULL_FOOD, 999999.123456789)
    text = json.dumps(
        {
            "version": 1,
            "name": ctl * 200,
            "portions": 9999999.123456789,
            "instructions": ctl * 20_000,
            "tags": [ctl * 40] * 20,
            "ingredients": [
                {"food_name": ctl * 100, "amount": 1234567.123456789,
                 "unit": ctl * 16, "food": nutrition}
            ] * 200,
        }
    )  # fmt: skip
    assert len(text.encode("utf-8")) > service.SHARE_DOCUMENT_MAX_BYTES
    with pytest.raises(service.ShareDocumentError, match=r"(?i)too large"):
        service.parse_share_document(text)


def test_a_recipe_that_would_serialise_past_the_cap_has_no_document() -> None:
    assert (
        _build(_share_recipe(), [_share_line()], _share_food(), max_bytes=100) is None
    )


@pytest.mark.parametrize("key", ["grams_per_ml", "grams_per_each"])
def test_a_unit_factor_of_zero_or_below_is_refused_and_unknown_or_positive_is_read(
    key: str,
) -> None:
    def with_food(value: float | None) -> str:
        doc = _build(_share_recipe(), [_share_line()], _share_food())
        assert doc is not None
        doc["ingredients"][0]["food"][key] = value
        return json.dumps(doc)

    with pytest.raises(
        service.ShareDocumentError, match=rf"ingredients\.0\.food\.{key}: "
    ):
        service.parse_share_document(with_food(0))
    with pytest.raises(service.ShareDocumentError):
        service.parse_share_document(with_food(-1))
    unknown = service.parse_share_document(with_food(None))
    assert unknown["ingredients"][0]["food"][key] is None
    known = service.parse_share_document(with_food(0.001))
    assert known["ingredients"][0]["food"][key] == 0.001


def test_a_nutrient_of_zero_is_read_as_a_value() -> None:
    doc = _build(_share_recipe(), [_share_line()], _share_food())
    assert doc is not None
    doc["ingredients"][0]["food"].update(calories=0, alcohol_g=0, caffeine_mg=0)
    parsed = service.parse_share_document(json.dumps(doc))
    assert parsed["ingredients"][0]["food"]["calories"] == 0


@pytest.mark.parametrize("char", ["\u000b", "\u000c", "\u0007", "\u0000", "\u001b"])
def test_the_builder_removes_a_control_character_from_every_string(char: str) -> None:
    doc = _build(
        _share_recipe(
            name=f"So{char}up",
            instructions=f"Mix.{char}Bake.",
            tags=(f"so{char}up", "dinner"),
        ),
        [
            _share_line(
                display_name=f"Len{char}tils",
                food_id=None,
                quantity=Quantity(1, f"g{char}"),
            ),
            _share_line(id="77777777-7777-4777-8777-777777777777", sort_order=1),
        ],
        _share_food(name=f"Red{char}lentils"),
    )
    assert doc is not None
    assert (doc["name"], doc["instructions"], doc["tags"]) == (
        "Soup", "Mix.Bake.", ["soup", "dinner"],
    )  # fmt: skip
    assert [(i["food_name"], i["unit"]) for i in doc["ingredients"]] == [
        ("Lentils", "g"), ("Redlentils", "g"),
    ]  # fmt: skip
    assert _parse_back(doc) == doc


def test_the_builder_keeps_tab_newline_and_carriage_return() -> None:
    doc = _build(
        _share_recipe(instructions="1. Rinse.\r\n2.\tSimmer.\n3.\u000bServe."), []
    )
    assert doc is not None
    assert doc["instructions"] == "1. Rinse.\r\n2.\tSimmer.\n3.Serve."


def test_a_text_of_only_control_characters_has_no_document_or_no_tag() -> None:
    assert _build(_share_recipe(name="\u0007\u0000"), []) is None
    doc = _build(_share_recipe(tags=("\u0007", "soup")), [])
    assert doc is not None
    assert doc["tags"] == ["soup"]


def test_the_parser_still_refuses_what_the_builder_removes() -> None:
    doc = _build(_share_recipe(), [_share_line()], _share_food())
    assert doc is not None
    doc["instructions"] = "Mix.\u000bBake."
    with pytest.raises(service.ShareDocumentError, match="control character"):
        service.parse_share_document(json.dumps(doc))


def test_a_per_100_ml_food_ships_its_basis_and_per_100_g_or_unknown_ships_none() -> (
    None
):
    cream = _build(
        _share_recipe(), [_share_line()], _share_food(nutrition_basis="100ml")
    )
    assert cream is not None
    assert cream["ingredients"][0]["food"]["nutrition_basis"] == "100ml"
    assert _parse_back(cream)["ingredients"][0]["food"]["nutrition_basis"] == "100ml"
    for basis in (None, "100g"):
        doc = _build(
            _share_recipe(), [_share_line()], _share_food(nutrition_basis=basis)
        )
        assert doc is not None
        assert "nutrition_basis" not in doc["ingredients"][0]["food"]
        assert "nutrition_basis" not in _parse_back(doc)["ingredients"][0]["food"]


# ----------------------------------------------------------------------------
# Reading a pasted share link or document, ported from d3bb0311's
# sharing-source.test.ts "isSharedRecipeJsonUrl", "readSharedRecipe: fetching a
# share link" and "readSharedRecipe: the document" (TS faked DNS and fetch; here
# FakeNet answers the safe fetcher).
# ----------------------------------------------------------------------------

SHARE_TOKEN = "A" * 43
SHARE_PUBLIC = "93.184.216.34"
SHARE_URL = f"https://kitchen.example/s/{SHARE_TOKEN}.json"
SHARE_PATH = f"/s/{SHARE_TOKEN}.json"
_JSON = {"content-type": "application/json"}


def _shared_doc(**over: Any) -> dict[str, Any]:
    doc: dict[str, Any] = {
        "version": 1,
        "name": "Lentil soup",
        "portions": 4,
        "instructions": "Simmer.",
        "tags": ["soup"],
        "ingredients": [
            {
                "food_name": "Red lentils",
                "amount": 200,
                "unit": "g",
                "food": {
                    "calories": 350, "protein_g": 25, "carbs_g": 60, "fat_g": 1.5,
                    "fiber_g": 11, "sugar_g": 2, "saturated_fat_g": 0.2,
                    "alcohol_g": None, "caffeine_mg": None, "grams_per_ml": None,
                    "grams_per_each": None,
                },
            }
        ],
    }  # fmt: skip
    doc.update(over)
    return doc


def _doc_page(**over: Any) -> safe_fetch.Response:
    return response(200, json.dumps(_shared_doc(**over)).encode(), _JSON)


def _share_net(
    pages: dict[tuple[str, str], safe_fetch.Response],
    dns: dict[str, list[str]] | None = None,
) -> FakeNet:
    return FakeNet({"kitchen.example": [SHARE_PUBLIC]} if dns is None else dns, pages)


def _asked(net: FakeNet) -> list[str]:
    """Each request as the link was written: the Host header over the address."""
    out: list[str] = []
    for r in net.sent:
        url = safe_fetch.parse_url(r.url)
        assert url is not None
        out.append(f"https://{r.headers.get('Host', url.host)}{url.pathname}")
    return out


async def _share_refusal(raw: str, net: FakeNet) -> service.SharedRecipeImportError:
    with pytest.raises(service.SharedRecipeImportError) as caught:
        await service.read_shared_recipe(raw, net.fetcher())
    return caught.value


def test_only_the_exact_json_path_on_https_is_a_share_document_address() -> None:
    def ok(text: str) -> bool:
        url = safe_fetch.parse_url(text)
        assert url is not None
        return service.is_shared_recipe_json_url(url)

    assert ok(SHARE_URL)
    for other in (
        f"https://kitchen.example/s/{SHARE_TOKEN}",
        f"http://kitchen.example/s/{SHARE_TOKEN}.json",
        "https://kitchen.example/other",
        f"https://127.0.0.1/s/{SHARE_TOKEN}.json",
    ):
        assert not ok(other)


async def test_a_share_link_fetches_its_json_address_and_reads_the_document() -> None:
    net = _share_net({("kitchen.example", SHARE_PATH): _doc_page()})
    doc = await service.read_shared_recipe(SHARE_URL, net.fetcher())
    assert doc["name"] == "Lentil soup"
    assert doc["ingredients"][0]["food"]["protein_g"] == 25
    assert _asked(net) == [SHARE_URL]
    page = _share_net({("kitchen.example", SHARE_PATH): _doc_page()})
    await service.read_shared_recipe(
        f"https://kitchen.example/s/{SHARE_TOKEN}", page.fetcher()
    )
    assert _asked(page) == [SHARE_URL]


async def test_a_share_fetch_asks_for_json_within_256_kb_and_10_s_and_skips_robots() -> (
    None
):
    calls: list[tuple[str, dict[str, Any]]] = []

    class Recording:
        async def fetch_page(self, url: str, **opts: Any) -> safe_fetch.FetchOk:
            calls.append((url, opts))
            return safe_fetch.FetchOk(
                url, 200, "application/json", json.dumps(_shared_doc())
            )

    await service.read_shared_recipe(SHARE_URL, cast(Any, Recording()))
    [(url, opts)] = calls
    assert url == SHARE_URL
    assert opts["accept"] == ["application/json"]
    assert opts["max_bytes"] == 256 * 1024
    assert opts["timeout_s"] == 10
    assert service.SHARE_FETCH_TIMEOUT_MS == 10_000
    assert opts["check_robots"] is False
    allowed = opts["redirect_allowed"]
    assert allowed(safe_fetch.parse_url(SHARE_URL)) is True
    assert allowed(safe_fetch.parse_url("https://kitchen.example/other")) is False


async def test_pasted_json_is_read_without_touching_the_network() -> None:
    net = _share_net({})
    doc = await service.read_shared_recipe(
        f"  {json.dumps(_shared_doc(name='Pasted'))}  ", net.fetcher()
    )
    assert doc["name"] == "Pasted"
    assert net.sent == []


async def test_http_another_path_and_a_malformed_token_never_reach_the_fetcher() -> (
    None
):
    net = _share_net({("kitchen.example", SHARE_PATH): _doc_page()})
    for raw in (
        f"http://kitchen.example/s/{SHARE_TOKEN}.json",
        "https://kitchen.example/other",
        f"https://kitchen.example/s/{'A' * 10}",
        f"https://kitchen.example/s/{SHARE_TOKEN}.json.json",
    ):
        assert (await _share_refusal(raw, net)).code == "not_share_link"
    assert net.sent == []


@pytest.mark.parametrize(
    "address",
    ["10.0.0.5", "127.0.0.1", "169.254.169.254", "192.168.1.9", "::1", "fd00::1",
     "::ffff:10.0.0.1"],
)  # fmt: skip
async def test_a_share_host_that_resolves_privately_is_refused_before_a_request(
    address: str,
) -> None:
    net = _share_net(
        {("kitchen.example", SHARE_PATH): _doc_page()}, {"kitchen.example": [address]}
    )
    err = await _share_refusal(SHARE_URL, net)
    assert err.code == "not_share_link"
    assert "address" in err.message
    assert net.sent == []


async def test_one_private_address_among_public_ones_refuses_the_share_link() -> None:
    net = _share_net(
        {("kitchen.example", SHARE_PATH): _doc_page()},
        {"kitchen.example": [SHARE_PUBLIC, "10.0.0.5"]},
    )
    assert (await _share_refusal(SHARE_URL, net)).code == "not_share_link"
    assert net.sent == []


def _moved(location: str, status: int = 302) -> safe_fetch.Response:
    return response(status, b"", {**_JSON, "location": location})


@pytest.mark.parametrize(
    ("location", "status"),
    [
        (f"https://169.254.169.254/s/{SHARE_TOKEN}.json", 302),
        (f"https://rebind.example/s/{SHARE_TOKEN}.json", 302),
        ("https://other.example/account", 302),
        (f"https://kitchen.example/s/{SHARE_TOKEN}", 302),
        (f"http://kitchen.example/s/{SHARE_TOKEN}.json", 301),
        (f"https://kitchen.example:8443/s/{SHARE_TOKEN}.json", 302),
        (f"https://localhost/s/{SHARE_TOKEN}.json", 302),
    ],
    ids=["metadata address", "a host that resolves privately",
         "another path on a public host", "the page address", "http",
         "another port", "localhost"],
)  # fmt: skip
async def test_a_share_redirect_anywhere_but_another_share_document_is_refused(
    location: str, status: int
) -> None:
    net = _share_net(
        {
            ("kitchen.example", SHARE_PATH): _moved(location, status),
            ("other.example", "/account"): _doc_page(),
            ("rebind.example", SHARE_PATH): _doc_page(),
            ("169.254.169.254", SHARE_PATH): _doc_page(),
        },
        {
            "kitchen.example": [SHARE_PUBLIC],
            "other.example": [SHARE_PUBLIC],
            "rebind.example": ["10.0.0.5"],
        },
    )
    assert (await _share_refusal(SHARE_URL, net)).code == "not_share_link"
    assert _asked(net) == [SHARE_URL]


async def test_a_share_redirect_to_another_share_document_is_followed() -> None:
    moved_path = f"/s/{'B' * 43}.json"
    net = _share_net(
        {
            ("kitchen.example", SHARE_PATH): _moved(
                f"https://share.example{moved_path}", 301
            ),
            ("share.example", moved_path): _doc_page(),
        },
        {"kitchen.example": [SHARE_PUBLIC], "share.example": [SHARE_PUBLIC]},
    )
    doc = await service.read_shared_recipe(SHARE_URL, net.fetcher())
    assert doc["name"] == "Lentil soup"
    assert _asked(net) == [SHARE_URL, f"https://share.example{moved_path}"]


async def _big_chunks() -> AsyncIterator[bytes]:
    for _ in range(4):
        yield b" " * (100 * 1024)


async def test_a_share_body_over_256_kb_is_too_large_however_it_arrives() -> None:
    padded = _share_net(
        {("kitchen.example", SHARE_PATH): _doc_page(instructions="x" * (300 * 1024))}
    )
    err = await _share_refusal(SHARE_URL, padded)
    assert err.code == "too_large"
    assert "too large" in err.message
    streamed = _share_net(
        {
            ("kitchen.example", SHARE_PATH): safe_fetch.Response(
                200, "", dict(_JSON), _big_chunks()
            )
        }
    )
    assert (await _share_refusal(SHARE_URL, streamed)).code == "too_large"
    pasted = json.dumps(_shared_doc(instructions="x" * (300 * 1024)))
    assert (await _share_refusal(pasted, _share_net({}))).code == "too_large"


async def _stalled() -> AsyncIterator[bytes]:
    yield b'{"version":'
    await asyncio.Event().wait()


async def test_a_share_fetch_that_does_not_answer_in_time_is_unreachable(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(service, "SHARE_FETCH_TIMEOUT_MS", 50)

    class Silent(FakeNet):
        async def send(self, request: safe_fetch.Request) -> safe_fetch.Response:
            self.sent.append(request)
            await asyncio.Event().wait()
            raise AssertionError

    silent = Silent({"kitchen.example": [SHARE_PUBLIC]}, {})
    err = await _share_refusal(SHARE_URL, silent)
    assert err.code == "unreachable"
    assert "answer" in err.message
    stall = _share_net(
        {
            ("kitchen.example", SHARE_PATH): safe_fetch.Response(
                200, "", dict(_JSON), _stalled()
            )
        }
    )
    assert (await _share_refusal(SHARE_URL, stall)).code == "unreachable"


@pytest.mark.parametrize(
    "content_type", ["text/html", "text/plain", "application/xml", ""]
)
async def test_a_share_answer_that_is_not_json_is_not_a_recipe(
    content_type: str,
) -> None:
    headers = {"content-type": content_type} if content_type else {}
    net = _share_net(
        {
            ("kitchen.example", SHARE_PATH): response(
                200, json.dumps(_shared_doc()).encode(), headers
            )
        }
    )
    assert (await _share_refusal(SHARE_URL, net)).code == "not_recipe"


async def test_json_that_is_not_a_document_is_not_a_recipe_and_a_charset_is_fine() -> (
    None
):
    for body in ("[1,2]", "null", '"soup"', "{}"):
        net = _share_net(
            {("kitchen.example", SHARE_PATH): response(200, body.encode(), _JSON)}
        )
        assert (await _share_refusal(SHARE_URL, net)).code == "not_recipe"
    charset = _share_net(
        {
            ("kitchen.example", SHARE_PATH): response(
                200,
                json.dumps(_shared_doc()).encode(),
                {"content-type": "application/json; charset=utf-8"},
            )
        }
    )
    doc = await service.read_shared_recipe(SHARE_URL, charset.fetcher())
    assert doc["name"] == "Lentil soup"


@pytest.mark.parametrize(
    ("status", "code"),
    [(404, "not_found"), (410, "not_found"), (401, "unreachable"), (403, "unreachable"),
     (429, "unreachable"), (500, "unreachable"), (502, "unreachable"),
     (503, "unreachable")],
)  # fmt: skip
async def test_a_share_link_that_fails_says_whether_it_is_gone_or_unreachable(
    status: int, code: str
) -> None:
    net = _share_net(
        {
            ("kitchen.example", SHARE_PATH): response(
                status, b"Not found", {"content-type": "text/plain"}
            )
        }
    )
    err = await _share_refusal(SHARE_URL, net)
    assert err.code == code
    if code == "not_found":
        assert "revoked" in err.message


async def test_a_network_failure_or_no_dns_answer_is_unreachable_with_no_raw_error() -> (
    None
):
    class Refused(FakeNet):
        async def send(self, request: safe_fetch.Request) -> safe_fetch.Response:
            raise ConnectionError("connect ECONNREFUSED 10.1.2.3:443")

    err = await _share_refusal(
        SHARE_URL, Refused({"kitchen.example": [SHARE_PUBLIC]}, {})
    )
    assert err.code == "unreachable"
    assert "10.1.2.3" not in err.message
    nowhere = _share_net({}, {})
    assert (await _share_refusal(SHARE_URL, nowhere)).code == "unreachable"


async def test_a_pasted_document_names_its_version_and_too_many_lines_is_not_a_recipe() -> (
    None
):
    net = _share_net({})
    err = await _share_refusal(json.dumps(_shared_doc(version=2)), net)
    assert err.code == "unsupported_version"
    assert "version 2" in err.message
    assert "version 1" in err.message
    many = _shared_doc()
    many["ingredients"] = many["ingredients"] * 201
    assert (await _share_refusal(json.dumps(many), net)).code == "not_recipe"
    extra = _shared_doc(household_id="X")
    extra["ingredients"][0]["food_id"] = "Y"
    doc = await service.read_shared_recipe(json.dumps(extra), net.fetcher())
    assert "household_id" not in doc
    assert "food_id" not in doc["ingredients"][0]


# ----------------------------------------------------------------------------
# Adding or dismissing a food a step mentions, ported from d3bb0311's
# recipe-mentions-check.test.ts "addMentionedIngredient", "a key is matched
# however it is spelled", "addMentionedIngredient's own cost" and
# "dismissFlaggedMention" (they ran on the memory stores; here on the real
# database, with a household whose catalog starts empty).
# ----------------------------------------------------------------------------

STEPS_EGGS = "Fry the rice.\nAdd 2 eggs and stir."


@pytest.fixture
def mentions(real_db: RealDb) -> RealDb:
    seed_household(real_db)
    return real_db


async def _imported(steps: str, *lines: service.ImportLine) -> str:
    made = await service.import_recipe_from_text(
        OWNER,
        household_id=HOUSEHOLD_ID,
        creator_id=OWNER_ID,
        text=f"Rice\n{steps}",
        instructions=steps,
        instructions_given=True,
        name="Fried rice",
        yield_portions=2,
        lines=lines or (service.ImportLine("rice", 200, "g"),),
    )
    return made.recipe.id


async def _hand_made() -> str:
    made = await service.create_recipe(
        service.Db(OWNER),
        household_id=HOUSEHOLD_ID,
        creator_id=OWNER_ID,
        name="Eggs on toast",
        yield_portions=1,
        instructions="Add 2 eggs.",
    )
    return made.id


async def _warnings(recipe_id: str) -> list[service.MentionWarning]:
    db = service.Db(OWNER)
    recipe = await db.get_recipe(HOUSEHOLD_ID, recipe_id)
    assert recipe is not None
    return await service.recipe_mention_warnings(
        db,
        HOUSEHOLD_ID,
        recipe,
        await db.list_ingredients(HOUSEHOLD_ID, recipe_id),
        await db.get_import(HOUSEHOLD_ID, recipe_id),
    )


async def _add_mention(recipe_id: str, key: str) -> Ingredient:
    return await service.add_mentioned_ingredient(OWNER, HOUSEHOLD_ID, recipe_id, key)


async def _dismiss(recipe_id: str, key: str) -> None:
    await service.dismiss_flagged_mention(OWNER, HOUSEHOLD_ID, recipe_id, key)


async def _dismissed(recipe_id: str) -> list[str]:
    row = await service.Db(OWNER).get_import(HOUSEHOLD_ID, recipe_id)
    assert row is not None
    return list(row.dismissed_mentions)


def _line_names(real: RealDb, recipe_id: str) -> list[str]:
    return [
        r[0]
        for r in real.rows(
            "select display_name from public.recipe_ingredients where recipe_id = %s "
            "order by sort_order",
            (recipe_id,),
        )
    ]


def _catalog_egg(real: RealDb, serving: tuple[str, float, str] | None = None) -> str:
    egg = "00000000-0000-4000-8000-0e0000000001"
    real.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "default_unit) values (%s, %s, 'food', 'Eggs', 'eggs', 'each')",
        (egg, HOUSEHOLD_ID),
    )
    if serving is not None:
        label, amount, unit = serving
        real.execute(
            "update public.foods set serving_label = %s, serving_amount = %s, "
            "serving_unit = %s where id = %s",
            (label, amount, unit, egg),
        )
    return egg


async def test_a_mentioned_egg_is_added_with_its_step_s_amount_and_note(
    mentions: RealDb,
) -> None:
    recipe_id = await _imported("Fry the rice.\nAdd 2 lightly beaten eggs and stir.")
    added = await _add_mention(recipe_id, "egg")
    assert added.quantity == Quantity(2, "each")
    assert added.note == "lightly beaten"
    assert "egg" in added.display_name.lower()
    assert (
        mentions.scalar("select count(*) from public.foods where name ilike 'egg%%'")
        == 1
    )
    assert len(_line_names(mentions, recipe_id)) == 2
    assert await _warnings(recipe_id) == []


async def test_a_mention_with_no_amount_is_one_each_or_the_food_s_pack_serving(
    mentions: RealDb,
) -> None:
    plain = await _imported("Fry the rice.\nScramble the egg into it.")
    assert (await _add_mention(plain, "egg")).quantity == Quantity(1, "each")
    mentions.execute("delete from public.recipes")
    mentions.execute("delete from public.foods")
    egg = _catalog_egg(mentions, ("1 egg (50 g)", 50, "g"))
    served = await _imported("Fry the rice.\nScramble the egg into it.")
    [warning] = await _warnings(served)
    assert warning.food_id == egg
    added = await _add_mention(served, "egg")
    assert (added.food_id, added.quantity) == (egg, Quantity(50, "g"))


async def test_a_mention_uses_the_catalog_food_the_warning_matched(
    mentions: RealDb,
) -> None:
    egg = _catalog_egg(mentions)
    recipe_id = await _imported(STEPS_EGGS)
    before = mentions.scalar("select count(*) from public.foods")
    assert (await _add_mention(recipe_id, "egg")).food_id == egg
    assert mentions.scalar("select count(*) from public.foods") == before


async def test_a_mention_s_food_archived_since_is_an_input_error_and_adds_nothing(
    mentions: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    _catalog_egg(mentions)
    recipe_id = await _imported("Fry the rice.\nScramble the egg into it.")

    async def archived(*_: Any, **__: Any) -> Food:
        raise service.foods.FoodsInputError("Unknown food.")

    monkeypatch.setattr(service.foods, "find_food_by_id", archived)
    with pytest.raises(service.RecipeInputError, match="no longer in the catalog"):
        await _add_mention(recipe_id, "egg")
    assert _line_names(mentions, recipe_id) == ["rice"]


async def test_an_unknown_or_already_handled_mention_is_an_error(
    mentions: RealDb,
) -> None:
    recipe_id = await _imported(STEPS_EGGS)
    with pytest.raises(service.RecipeInputError, match="no longer flagged"):
        await _add_mention(recipe_id, "kale")
    await _add_mention(recipe_id, "egg")
    with pytest.raises(service.RecipeInputError, match="no longer flagged"):
        await _add_mention(recipe_id, "egg")


async def test_adding_a_mention_keeps_a_saved_recipe_saved_with_no_problems(
    mentions: RealDb,
) -> None:
    recipe_id = await _imported(STEPS_EGGS)
    db = service.Db(OWNER)
    saved, _, problems, _ = await service.save_recipe_draft(db, HOUSEHOLD_ID, recipe_id)
    assert (saved, problems) == (True, [])
    await _add_mention(recipe_id, "egg")
    recipe = await db.get_recipe(HOUSEHOLD_ID, recipe_id)
    assert recipe is not None
    assert recipe.verification == "verified"
    row = await db.get_import(HOUSEHOLD_ID, recipe_id)
    assert row is not None
    assert list(row.problems) == []


async def test_adding_a_mention_keeps_a_saved_recipe_saved_beside_a_to_taste_line(
    mentions: RealDb,
) -> None:
    recipe_id = await _imported(
        "Fry the rice and the onion.\nScramble 2 eggs.",
        service.ImportLine("rice", 200, "g"),
        service.ImportLine("Onion", None, None, "finely chopped"),
    )
    # Saved as TS's test seeded it (verified), the onion still left to taste.
    mentions.execute(
        "update public.recipes set verification = 'verified', draft_expires_at = null "
        "where id = %s",
        (recipe_id,),
    )
    db = service.Db(OWNER)
    await _add_mention(recipe_id, "egg")
    recipe = await db.get_recipe(HOUSEHOLD_ID, recipe_id)
    assert recipe is not None
    assert recipe.verification == "verified"
    assert any("egg" in n.lower() for n in _line_names(mentions, recipe_id))


@pytest.mark.parametrize("spelled", ["Egg", "EGGS", " egg "])
async def test_a_mention_is_added_whatever_the_key_s_spelling(
    mentions: RealDb, spelled: str
) -> None:
    recipe_id = await _imported(STEPS_EGGS)
    assert "egg" in (await _add_mention(recipe_id, spelled)).display_name.lower()


async def test_a_dismissal_stores_the_detector_s_key_trimmed_and_cut_to_120(
    mentions: RealDb,
) -> None:
    recipe_id = await _imported(STEPS_EGGS)
    db = service.Db(OWNER)
    await service.dismiss_recipe_mention(db, HOUSEHOLD_ID, recipe_id, "  EGGS ")
    await service.dismiss_recipe_mention(db, HOUSEHOLD_ID, recipe_id, "Egg")
    assert await _dismissed(recipe_id) == ["egg"]
    assert await _warnings(recipe_id) == []
    other = await _imported("Fry the rice.")
    await service.dismiss_recipe_mention(db, HOUSEHOLD_ID, other, "Pickled  Beets")
    await service.dismiss_recipe_mention(db, HOUSEHOLD_ID, other, "x" * 300)
    stored = await _dismissed(other)
    assert stored[0] == "pickled beets"
    assert len(stored[1]) == 120


async def test_a_flagged_mention_is_dismissed_in_any_spelling(mentions: RealDb) -> None:
    recipe_id = await _imported(STEPS_EGGS)
    await _dismiss(recipe_id, "EGGS")
    assert await _dismissed(recipe_id) == ["egg"]
    assert await _warnings(recipe_id) == []


async def test_a_catalog_food_whose_name_passes_the_key_cap_is_dismissed(
    mentions: RealDb,
) -> None:
    long_name = "stone ground whole wheat " * 7 + "flour"
    assert len(long_name) > 120
    mentions.execute(
        "insert into public.foods (household_id, kind, name, normalized_name, "
        "default_unit) values (%s, 'food', %s, %s, 'g')",
        (HOUSEHOLD_ID, long_name, long_name),
    )
    recipe_id = await _imported(f"Fry the rice.\nStir in the {long_name}.")
    [warning] = await _warnings(recipe_id)
    await _dismiss(recipe_id, warning.key)
    assert await _warnings(recipe_id) == []


async def test_a_food_not_flagged_or_a_recipe_with_no_step_check_is_an_error(
    mentions: RealDb,
) -> None:
    recipe_id = await _imported(STEPS_EGGS)
    with pytest.raises(service.RecipeInputError, match="no longer flagged"):
        await _dismiss(recipe_id, "kale")
    await _dismiss(recipe_id, "egg")
    with pytest.raises(service.RecipeInputError, match="no longer flagged"):
        await _dismiss(recipe_id, "egg")
    hand_made = await _hand_made()
    for act in (_dismiss, _add_mention):
        with pytest.raises(
            service.RecipeInputError, match=r"^This recipe has no step check\.$"
        ):
            await act(hand_made, "egg")


def test_recipe_lines_keep_pints_quarts_and_gallons_as_their_own_unit() -> None:
    """d3bb0311 unit-conversion.test.ts "unit table"."""
    parsed = service.parse_ingredient_lines(
        ["1 pint heavy cream", "2 quarts chicken stock", "1 gallon water"]
    )
    got: list[tuple[float, str]] = []
    for item in parsed.items:
        assert item.quantity is not None
        got.append((item.quantity.amount, item.quantity.unit))
    assert got == [
        (1, "pint"),
        (2, "quart"),
        (1, "gallon"),
    ]


# ----------------------------------------------------------------------------
# Aligning one person's change into the base, resetting a person's version, and
# what every other person cooks after an align, ported from d3bb0311's
# recipe-variants.test.ts (which ran on the memory stores).
# ----------------------------------------------------------------------------

CAROL = MEMBER_ID


@dataclass
class Al:
    db: service.Db
    recipe_id: str
    pasta: service.Ingredient
    cheese: service.Ingredient
    peas: Food
    gouda: Food

    async def food(self, name: str) -> Food:
        return await service.with_foods(
            self.db,
            lambda store: service.foods.find_or_create_manual_food(
                store, HH, "food", name
            ),
        )

    async def set(self, user_id: str, **args: Any) -> service.Override:
        return await service.set_recipe_variant(
            self.db, household_id=HH, recipe_id=self.recipe_id, user_id=user_id, **args
        )

    async def rows(self) -> list[service.Override]:
        return await self.db.list_overrides(HH, self.recipe_id)

    async def base(self) -> list[service.Ingredient]:
        return await self.db.list_ingredients(HH, self.recipe_id)

    async def line(self, ingredient_id: str) -> service.Ingredient:
        return next(r for r in await self.base() if r.id == ingredient_id)

    async def key_for(self, user_id: str, ref: str) -> str:
        row = next(
            (
                r
                for r in await self.rows()
                if r.user_id == user_id and ref in (r.id, r.ingredient_id)
            ),
            None,
        )
        return "" if row is None else service.override_key(row)

    async def align(
        self, user_id: str, ref: str, row_key: str | None = None, **over: Any
    ) -> service.AlignResult:
        args: dict[str, Any] = {
            "household_id": HH,
            "recipe_id": self.recipe_id,
            "user_id": user_id,
            "ref": ref,
            "row_key": await self.key_for(user_id, ref) if row_key is None else row_key,
        }
        args.update(over)
        return await service.align_change(OWNER, **args)

    async def cooked(self, user_id: str) -> list[tuple[str, str | None, Any]]:
        """Everything one person cooks from the recipe, whatever rows make it so."""
        version = service.variant_for(
            self.recipe_id, await self.base(), await self.rows(), user_id
        )
        return sorted(
            (
                (
                    v.line.display_name,
                    v.line.food_id,
                    None
                    if v.line.quantity is None
                    else (float(v.line.quantity.amount), v.line.quantity.unit),
                )
                for v in version.lines
            ),
            key=lambda t: t[0],
        )


@pytest.fixture
async def al(kitchen: RealDb) -> Al:
    db = service.Db(OWNER)
    made = await service.create_recipe(
        db,
        household_id=HH,
        creator_id=ALICE,
        name="Mac",
        yield_portions=4,
        instructions="Boil. Mix.",
    )
    pasta = await service.add_manual_ingredient(
        db, HH, made.id, "Pasta", amount=400, unit="g"
    )
    cheese = await service.add_manual_ingredient(
        db, HH, made.id, "Cheese", amount=200, unit="g"
    )
    out = Al(db, made.id, pasta, cheese, cast(Food, None), cast(Food, None))
    out.peas = await out.food("Peas")
    out.gouda = await out.food("Gouda")
    return out


def _qty(line: service.Ingredient) -> tuple[float, str] | None:
    q = line.quantity
    return None if q is None else (float(q.amount), q.unit)


# ---- aligning one person's change into the base


async def test_what_the_admin_saw_is_what_is_pushed_and_a_row_saved_again_since_is_refused(
    al: Al,
) -> None:
    await al.set(
        ALICE, action="amount", ingredient_id=al.cheese.id, amount=50, unit="g"
    )
    compared = service.compare_versions(
        al.recipe_id, await al.base(), await al.rows(), [ALICE, BOB]
    )
    seen = compared.versions[0].differences[0]
    await al.set(
        ALICE,
        action="food",
        ingredient_id=al.cheese.id,
        food_id=al.peas.id,
        amount=500,
        unit="g",
    )
    with pytest.raises(
        service.RecipeInputError, match=r"^Their change changed; look again\.$"
    ):
        await al.align(ALICE, seen.ref, seen.row_key)
    assert _qty(await al.line(al.cheese.id)) == (200, "g")
    assert len(await al.rows()) == 1
    await al.align(ALICE, al.cheese.id)
    assert (await al.line(al.cheese.id)).food_id == al.peas.id


async def test_an_added_line_the_person_saved_again_since_is_refused_too(
    al: Al,
) -> None:
    added = await al.set(ALICE, action="add", food_id=al.peas.id, amount=40, unit="g")
    row_key = await al.key_for(ALICE, added.id)
    before = await al.base()
    await al.set(ALICE, action="add", food_id=al.peas.id, amount=400, unit="g")
    with pytest.raises(
        service.RecipeInputError, match=r"^Their change changed; look again\.$"
    ):
        await al.align(ALICE, added.id, row_key)
    assert await al.base() == before


async def test_an_amount_becomes_the_base_amount_for_everyone_who_did_not_override_it(
    al: Al,
) -> None:
    await al.set(
        ALICE, action="amount", ingredient_id=al.cheese.id, amount=50, unit="g"
    )
    result = await al.align(ALICE, al.cheese.id)
    assert (result.kind, result.ingredient_id, result.removed, result.kept) == (
        "amount",
        al.cheese.id,
        1,
        [],
    )
    assert _qty(await al.line(al.cheese.id)) == (50, "g")
    assert await al.rows() == []
    assert ("Cheese", al.cheese.food_id, (50, "g")) in await al.cooked(CAROL)


async def test_another_person_s_identical_amount_is_removed_and_a_different_one_kept(
    al: Al,
) -> None:
    await al.set(
        ALICE, action="amount", ingredient_id=al.cheese.id, amount=0.05, unit="kg"
    )
    await al.set(BOB, action="amount", ingredient_id=al.cheese.id, amount=50, unit="g")
    await al.set(
        CAROL, action="amount", ingredient_id=al.cheese.id, amount=120, unit="g"
    )
    result = await al.align(ALICE, al.cheese.id)
    assert result.removed == 2
    assert result.kept == [(CAROL, "amount")]
    assert [(r.user_id, float(cast(float, r.amount))) for r in await al.rows()] == [
        (CAROL, 120)
    ]


async def test_a_swap_changes_the_base_food_and_matching_swaps_go_but_a_removal_stays(
    al: Al,
) -> None:
    for who in (ALICE, BOB):
        await al.set(
            who,
            action="food",
            ingredient_id=al.cheese.id,
            food_id=al.gouda.id,
            amount=150,
            unit="g",
        )
    await al.set(CAROL, action="remove", ingredient_id=al.cheese.id)
    result = await al.align(ALICE, al.cheese.id)
    assert (result.kind, result.removed, result.kept) == (
        "swapped",
        2,
        [(CAROL, "remove")],
    )
    cheese = await al.line(al.cheese.id)
    assert (cheese.food_id, cheese.display_name, _qty(cheese)) == (
        al.gouda.id,
        "Gouda",
        (150, "g"),
    )


async def test_another_person_s_swap_to_the_same_food_with_another_amount_is_kept(
    al: Al,
) -> None:
    for who, amount in ((ALICE, 150), (BOB, 90)):
        await al.set(
            who,
            action="food",
            ingredient_id=al.cheese.id,
            food_id=al.gouda.id,
            amount=amount,
            unit="g",
        )
    result = await al.align(ALICE, al.cheese.id)
    assert (result.removed, result.kept) == (1, [(BOB, "food")])


async def test_aligning_a_swap_leaves_another_person_s_amount_on_the_old_food(
    al: Al,
) -> None:
    eggs = await service.add_manual_ingredient(
        al.db, HH, al.recipe_id, "Eggs", amount=2, unit="each"
    )
    tofu = await al.food("Tofu")
    await al.set(
        ALICE,
        action="food",
        ingredient_id=eggs.id,
        food_id=tofu.id,
        amount=200,
        unit="g",
    )
    await al.set(BOB, action="amount", ingredient_id=eggs.id, amount=3, unit="each")
    await al.set(CAROL, action="amount", ingredient_id=eggs.id, amount=None)
    result = await al.align(ALICE, eggs.id)
    line = await al.line(eggs.id)
    assert (line.food_id, line.display_name, _qty(line)) == (
        tofu.id,
        "Tofu",
        (200, "g"),
    )
    assert ("Eggs", eggs.food_id, (3, "each")) in await al.cooked(BOB)
    assert ("Eggs", eggs.food_id, None) in await al.cooked(CAROL)
    assert sorted(result.kept) == sorted([(BOB, "food"), (CAROL, "food")])


async def test_an_align_that_finds_a_row_changed_since_it_read_it_is_refused(
    al: Al, monkeypatch: pytest.MonkeyPatch
) -> None:
    """d3bb0311 raced a save between the read and the delete. A real save waits
    on the align lock, so the race is made inside the align's own transaction:
    the delete still refuses a row that is no longer what was read."""
    for who in (ALICE, BOB):
        await al.set(
            who, action="amount", ingredient_id=al.cheese.id, amount=3, unit="g"
        )
    key = await al.key_for(ALICE, al.cheese.id)
    real = service.repo.list_overrides

    async def racing(tx: Any, household_id: str, recipe_id: str) -> Any:
        snapshot = await real(tx, household_id, recipe_id)
        await tx.execute(
            "update public.recipe_variant_overrides set amount = 5, "
            "updated_at = updated_at + interval '1 second' where user_id = %s",
            (BOB,),
        )
        return snapshot

    monkeypatch.setattr(service.repo, "list_overrides", racing)
    with pytest.raises(service.RecipeInputError, match="changed while"):
        await al.align(ALICE, al.cheese.id, key)
    monkeypatch.setattr(service.repo, "list_overrides", real)
    assert _qty(await al.line(al.cheese.id)) == (200, "g")
    assert sorted(
        (r.user_id, float(cast(float, r.amount))) for r in await al.rows()
    ) == [
        (OWNER_ID, 3),
        (ADMIN_ID, 3),
    ]


async def test_an_align_of_a_change_the_person_edited_meanwhile_is_refused(
    al: Al, monkeypatch: pytest.MonkeyPatch
) -> None:
    await al.set(
        ALICE, action="amount", ingredient_id=al.cheese.id, amount=50, unit="g"
    )
    key = await al.key_for(ALICE, al.cheese.id)
    real = service.repo.list_overrides

    async def racing(tx: Any, household_id: str, recipe_id: str) -> Any:
        snapshot = await real(tx, household_id, recipe_id)
        await tx.execute(
            "update public.recipe_variant_overrides set amount = 70 where user_id = %s",
            (ALICE,),
        )
        return snapshot

    monkeypatch.setattr(service.repo, "list_overrides", racing)
    with pytest.raises(service.RecipeInputError, match="changed while"):
        await al.align(ALICE, al.cheese.id, key)
    monkeypatch.setattr(service.repo, "list_overrides", real)
    assert _qty(await al.line(al.cheese.id)) == (200, "g")
    assert [float(cast(float, r.amount)) for r in await al.rows()] == [50]


async def test_an_added_line_becomes_a_base_ingredient_and_a_different_add_an_amount(
    al: Al,
) -> None:
    for who, amount in ((ALICE, 40), (BOB, 40), (CAROL, 90)):
        await al.set(who, action="add", food_id=al.peas.id, amount=amount, unit="g")
    alice_row = next(r for r in await al.rows() if r.user_id == ALICE)
    result = await al.align(ALICE, alice_row.id)
    assert (result.kind, result.removed, result.converted) == ("added", 2, 1)
    ingredients = await al.base()
    assert len(ingredients) == 3
    peas = next(r for r in ingredients if r.food_id == al.peas.id)
    assert (peas.display_name, _qty(peas), peas.sort_order) == ("Peas", (40, "g"), 2)
    assert result.ingredient_id == peas.id
    left = await al.rows()
    assert [
        (r.user_id, r.action, r.ingredient_id, float(cast(float, r.amount)), r.unit)
        for r in left
    ] == [(CAROL, "amount", peas.id, 90, "g")]
    assert [c for c in await al.cooked(CAROL) if c[1] == al.peas.id] == [
        ("Peas", al.peas.id, (90, "g"))
    ]


async def test_a_removal_is_not_aligned(al: Al) -> None:
    await al.set(ALICE, action="remove", ingredient_id=al.cheese.id)
    with pytest.raises(
        service.RecipeInputError, match=r"^A removed ingredient can't be aligned"
    ):
        await al.align(ALICE, al.cheese.id)
    assert len(await al.rows()) == 1
    assert len(await al.base()) == 2


async def test_a_change_that_no_longer_exists_is_refused_and_nothing_changes(
    al: Al,
) -> None:
    await al.set(
        ALICE, action="amount", ingredient_id=al.cheese.id, amount=50, unit="g"
    )
    for user_id, ref in ((BOB, al.cheese.id), (ALICE, "no-such-ingredient")):
        with pytest.raises(
            service.RecipeInputError, match=r"^That change no longer exists\.$"
        ):
            await al.align(user_id, ref)
    assert _qty(await al.line(al.cheese.id)) == (200, "g")
    assert len(await al.rows()) == 1


async def test_an_align_of_another_household_s_recipe_is_refused(al: Al) -> None:
    await al.set(
        ALICE, action="amount", ingredient_id=al.cheese.id, amount=50, unit="g"
    )
    with pytest.raises(service.RecipeInputError, match=r"^Unknown recipe\.$"):
        await al.align(ALICE, al.cheese.id, "", household_id=OTHER_HOUSEHOLD_ID)
    assert len(await al.rows()) == 1


async def test_a_draft_stays_a_draft_after_an_align(al: Al, kitchen: RealDb) -> None:
    kitchen.execute(
        "update public.recipes set verification = 'unverified' where id = %s",
        (al.recipe_id,),
    )
    await al.set(
        ALICE, action="amount", ingredient_id=al.cheese.id, amount=50, unit="g"
    )
    await al.align(ALICE, al.cheese.id)
    recipe = await al.db.get_recipe(HH, al.recipe_id)
    assert recipe is not None
    assert recipe.verification == "unverified"


# ---- resetting a person's version


async def _two_versions(al: Al) -> None:
    for who in (ALICE, BOB):
        await al.set(
            who, action="amount", ingredient_id=al.cheese.id, amount=50, unit="g"
        )
        await al.set(who, action="add", food_id=al.peas.id, amount=40, unit="g")


async def _shown(al: Al, user_id: str) -> list[str]:
    return (
        await service.preview_reset(
            al.db, household_id=HH, recipe_id=al.recipe_id, user_id=user_id
        )
    ).row_keys


async def _reset(al: Al, user_id: str, keys: list[str], **over: Any) -> int:
    args: dict[str, Any] = {
        "household_id": HH,
        "recipe_id": al.recipe_id,
        "user_id": user_id,
        "row_keys": keys,
    }
    args.update(over)
    return await service.reset_variant(OWNER, **args)


async def test_a_reset_removes_every_row_of_that_person_and_no_one_else_s(
    al: Al,
) -> None:
    await _two_versions(al)
    assert await _reset(al, ALICE, await _shown(al, ALICE)) == 2
    assert [r.user_id for r in await al.rows()] == [BOB, BOB]


async def test_preview_reset_says_what_would_go_and_changes_nothing(al: Al) -> None:
    await _two_versions(al)
    preview = await service.preview_reset(
        al.db, household_id=HH, recipe_id=al.recipe_id, user_id=ALICE
    )
    assert (preview.override_count, len(preview.row_keys)) == (2, 2)
    assert [d.kind for d in preview.differences] == ["amount", "added"]
    assert len(await al.rows()) == 4
    with pytest.raises(service.RecipeInputError, match="has no version"):
        await service.preview_reset(
            al.db, household_id=HH, recipe_id=al.recipe_id, user_id=CAROL
        )


async def test_a_reset_refuses_a_person_with_no_version_and_another_household_s_recipe(
    al: Al,
) -> None:
    await _two_versions(al)
    with pytest.raises(service.RecipeInputError, match="has no version"):
        await _reset(al, CAROL, [])
    with pytest.raises(service.RecipeInputError, match=r"^Unknown recipe\.$"):
        await _reset(
            al, ALICE, await _shown(al, ALICE), household_id=OTHER_HOUSEHOLD_ID
        )
    assert len(await al.rows()) == 4


async def test_a_reset_confirm_takes_the_rows_shown_not_ones_saved_since(
    al: Al,
) -> None:
    await _two_versions(al)
    keys = await _shown(al, BOB)
    ghee = await al.food("Ghee")
    await al.db.save_override(
        service.NewOverride(
            HH,
            al.recipe_id,
            BOB,
            None,
            "add",
            amount=10,
            unit="g",
            food_id=ghee.id,
            display_name="Ghee",
        )
    )
    with pytest.raises(
        service.RecipeInputError, match=r"^Their version changed; look again\.$"
    ):
        await _reset(al, BOB, keys)
    assert len(await al.rows()) == 5


async def test_a_reset_confirm_refuses_a_row_saved_again_and_one_that_is_gone(
    al: Al,
) -> None:
    await _two_versions(al)
    keys = await _shown(al, ALICE)
    first = next(
        r for r in await al.rows() if r.user_id == ALICE and r.action == "amount"
    )
    await al.db.save_override(
        service.NewOverride(
            HH, al.recipe_id, ALICE, first.ingredient_id, "amount", amount=60, unit="g"
        )
    )
    changed = r"^Their version changed; look again\.$"
    with pytest.raises(service.RecipeInputError, match=changed):
        await _reset(al, ALICE, keys)
    now = await _shown(al, ALICE)
    await al.db.delete_override(HH, al.recipe_id, ALICE, first.id)
    with pytest.raises(service.RecipeInputError, match=changed):
        await _reset(al, ALICE, now)
    with pytest.raises(service.RecipeInputError, match=changed):
        await _reset(al, BOB, [])
    assert len(await al.rows()) == 3


# ---- aligning never changes what another person cooks

_PEOPLE = {
    name: f"00000000-0000-4000-8000-0100000001{n:02d}"
    for n, name in enumerate(
        (
            "amount_same",
            "amount_other",
            "amount_taste",
            "food_with_amount",
            "food_no_amount",
            "food_taste",
            "food_target_no_amount",
            "removed",
            "added",
        )
    )
}


async def _every_kind_of_row(al: Al, kitchen: RealDb) -> None:
    for user_id in _PEOPLE.values():
        kitchen.execute(
            "insert into public.users (id, email) values (%s, %s)",
            (user_id, f"{user_id[-3:]}@example.invalid"),
        )
    p = _PEOPLE
    c = al.cheese.id
    await al.set(
        p["amount_same"], action="amount", ingredient_id=c, amount=150, unit="g"
    )
    await al.set(
        p["amount_other"], action="amount", ingredient_id=c, amount=120, unit="g"
    )
    await al.set(p["amount_taste"], action="amount", ingredient_id=c, amount=None)
    await al.set(
        p["food_with_amount"],
        action="food",
        ingredient_id=c,
        food_id=al.peas.id,
        amount=50,
        unit="g",
    )
    await al.set(
        p["food_no_amount"], action="food", ingredient_id=c, food_id=al.peas.id
    )
    await al.set(
        p["food_taste"],
        action="food",
        ingredient_id=c,
        food_id=al.peas.id,
        amount=None,
        unit="g",
    )
    await al.set(
        p["food_target_no_amount"], action="food", ingredient_id=c, food_id=al.gouda.id
    )
    await al.set(p["removed"], action="remove", ingredient_id=c)
    await al.set(p["added"], action="add", food_id=al.peas.id, amount=40, unit="g")


def _others() -> list[str]:
    return [v for k, v in _PEOPLE.items() if k != "added"]


async def test_a_swap_align_leaves_every_other_person_cooking_what_they_cooked(
    al: Al, kitchen: RealDb
) -> None:
    await _every_kind_of_row(al, kitchen)
    await al.set(
        ALICE,
        action="food",
        ingredient_id=al.cheese.id,
        food_id=al.gouda.id,
        amount=150,
        unit="g",
    )
    before = {who: await al.cooked(who) for who in _others()}
    await al.align(ALICE, al.cheese.id)
    assert {who: await al.cooked(who) for who in _others()} == before
    assert ("Cheese", al.cheese.food_id, (150, "g")) in await al.cooked(
        _PEOPLE["amount_same"]
    )
    assert ("Peas", al.peas.id, (200, "g")) in await al.cooked(
        _PEOPLE["food_no_amount"]
    )
    assert ("Gouda", al.gouda.id, (200, "g")) in await al.cooked(
        _PEOPLE["food_target_no_amount"]
    )
    added = await al.cooked(_PEOPLE["added"])
    assert ("Gouda", al.gouda.id, (150, "g")) in added
    assert ("Peas", al.peas.id, (40, "g")) in added
    assert ("Gouda", al.gouda.id, (150, "g")) in await al.cooked(ALICE)


async def test_an_amount_align_leaves_every_other_person_cooking_what_they_cooked(
    al: Al, kitchen: RealDb
) -> None:
    await _every_kind_of_row(al, kitchen)
    await al.set(
        ALICE, action="amount", ingredient_id=al.cheese.id, amount=150, unit="g"
    )
    before = {who: await al.cooked(who) for who in _others()}
    result = await al.align(ALICE, al.cheese.id)
    assert {who: await al.cooked(who) for who in _others()} == before
    assert result.removed == 2
    assert ("Peas", al.peas.id, (200, "g")) in await al.cooked(
        _PEOPLE["food_no_amount"]
    )


async def test_a_base_left_to_taste_stays_to_taste_for_a_swap_with_no_amount(
    al: Al,
) -> None:
    salt = await service.add_manual_ingredient(al.db, HH, al.recipe_id, "Salt")
    await al.set(BOB, action="food", ingredient_id=salt.id, food_id=al.peas.id)
    await al.set(ALICE, action="amount", ingredient_id=salt.id, amount=5, unit="g")
    before = await al.cooked(BOB)
    await al.align(ALICE, salt.id)
    assert await al.cooked(BOB) == before
    assert ("Peas", al.peas.id, None) in await al.cooked(BOB)


# ---- the rest of d3bb0311 recipe-variants.test.ts: a swapped food keeps its unit
# (the cases not ported above), a base edit, the row mapper, one food in
# convertible units, merging added foods and one added row per person.


async def _stir_fry(al: Al) -> tuple[str, service.Ingredient, Food]:
    made = await service.create_recipe(
        al.db, household_id=HH, creator_id=ALICE, name="Stir fry", yield_portions=1
    )
    meat = await service.add_manual_ingredient(
        al.db, HH, made.id, "Chicken", amount=500, unit="g"
    )
    return made.id, meat, await al.food("Tofu")


async def _bob_line(al: Al, recipe_id: str) -> service.Ingredient:
    return (
        service.variant_for(
            recipe_id,
            await al.db.list_ingredients(HH, recipe_id),
            await al.db.list_overrides(HH, recipe_id),
            BOB,
        )
        .lines[0]
        .line
    )


async def _bob_set(al: Al, recipe_id: str, **args: Any) -> service.Override:
    return await service.set_recipe_variant(
        al.db, household_id=HH, recipe_id=recipe_id, user_id=BOB, **args
    )


async def test_an_amount_on_a_swapped_ingredient_keeps_the_swapped_food(al: Al) -> None:
    rid, meat, tofu = await _stir_fry(al)
    await _bob_set(al, rid, action="food", ingredient_id=meat.id, food_id=tofu.id)
    await _bob_set(
        al, rid, action="amount", ingredient_id=meat.id, amount=250, unit="g"
    )
    line = await _bob_line(al, rid)
    assert (line.display_name, _qty(line)) == ("Tofu", (250, "g"))
    assert len(await al.db.list_overrides(HH, rid)) == 1


async def test_a_swap_with_no_amount_after_the_person_s_amount_keeps_it_and_its_unit(
    al: Al,
) -> None:
    rid, meat, tofu = await _stir_fry(al)
    await _bob_set(
        al, rid, action="amount", ingredient_id=meat.id, amount=250, unit="g"
    )
    await _bob_set(al, rid, action="food", ingredient_id=meat.id, food_id=tofu.id)
    line = await _bob_line(al, rid)
    assert (line.display_name, _qty(line)) == ("Tofu", (250, "g"))
    assert len(await al.db.list_overrides(HH, rid)) == 1


async def test_a_second_swap_with_no_amount_keeps_the_amount_the_first_kept(
    al: Al,
) -> None:
    rid, meat, tofu = await _stir_fry(al)
    tempeh = await al.food("Tempeh")
    await _bob_set(
        al, rid, action="amount", ingredient_id=meat.id, amount=250, unit="g"
    )
    await _bob_set(al, rid, action="food", ingredient_id=meat.id, food_id=tofu.id)
    await _bob_set(al, rid, action="food", ingredient_id=meat.id, food_id=tempeh.id)
    line = await _bob_line(al, rid)
    assert (line.display_name, _qty(line)) == ("Tempeh", (250, "g"))
    assert len(await al.db.list_overrides(HH, rid)) == 1


async def test_a_swap_with_no_amount_keeps_to_taste_and_one_with_an_amount_replaces_it(
    al: Al,
) -> None:
    rid, meat, tofu = await _stir_fry(al)
    await _bob_set(al, rid, action="amount", ingredient_id=meat.id)
    await _bob_set(al, rid, action="food", ingredient_id=meat.id, food_id=tofu.id)
    tasted = await _bob_line(al, rid)
    assert (tasted.display_name, tasted.quantity) == ("Tofu", None)
    tempeh = await al.food("Tempeh")
    await _bob_set(al, rid, action="food", ingredient_id=meat.id, food_id=tempeh.id)
    assert (await _bob_line(al, rid)).quantity is None
    await _bob_set(
        al,
        rid,
        action="food",
        ingredient_id=meat.id,
        food_id=tofu.id,
        amount=100,
        unit="g",
    )
    assert _qty(await _bob_line(al, rid)) == (100, "g")


async def test_a_swap_with_no_earlier_row_reads_the_base_amount(al: Al) -> None:
    rid, meat, tofu = await _stir_fry(al)
    await _bob_set(al, rid, action="food", ingredient_id=meat.id, food_id=tofu.id)
    assert _qty(await _bob_line(al, rid)) == (500, "g")


async def test_a_base_edit_reaches_a_stored_version_and_a_deleted_base_line_drops_its_change(
    al: Al,
) -> None:
    await al.set(
        ALICE, action="amount", ingredient_id=al.cheese.id, amount=50, unit="g"
    )
    await service.update_recipe_ingredient(
        al.db, HH, al.recipe_id, al.pasta.id, amount=500
    )
    rows = await al.rows()
    version = service.variant_for(al.recipe_id, await al.base(), rows, ALICE)
    assert [_qty(v.line) for v in version.lines] == [(500, "g"), (50, "g")]
    await service.remove_recipe_ingredient(al.db, HH, al.recipe_id, al.cheese.id)
    after = service.variant_for(al.recipe_id, await al.base(), rows, ALICE)
    assert [v.line.display_name for v in after.lines] == ["Pasta"]
    assert after.override_count == 0


def test_a_stored_override_row_reads_back_as_its_override() -> None:
    from datetime import UTC, datetime

    row = {
        "id": "o1",
        "household_id": HH,
        "recipe_id": "recipe-1",
        "user_id": ALICE,
        "ingredient_id": "i2",
        "action": "food",
        "amount": "12.5",
        "unit": "g",
        "food_id": "f-vegan",
        "display_name": "Vegan cheese",
        "created_at": datetime(2026, 1, 1, 0, 0, 1, tzinfo=UTC),
        "updated_at": "2026-01-01T00:00:01.000Z",
    }
    assert service.override_from_row(row) == service.Override(
        id="o1",
        household_id=HH,
        recipe_id="recipe-1",
        user_id=ALICE,
        ingredient_id="i2",
        action="food",
        amount=12.5,
        unit="g",
        food_id="f-vegan",
        display_name="Vegan cheese",
        created_at="2026-01-01T00:00:01.000Z",
        updated_at="2026-01-01T00:00:01.000Z",
    )


async def _bread(al: Al) -> tuple[str, service.Ingredient]:
    """Base 300 g flour; Bob's version says 0.3 kg."""
    made = await service.create_recipe(
        al.db, household_id=HH, creator_id=ALICE, name="Bread", yield_portions=1
    )
    flour = await service.add_ingredient_by_id(
        al.db, HH, made.id, FLOUR, amount=300, unit="g"
    )
    await _bob_set(
        al, made.id, action="amount", ingredient_id=flour.id, amount=0.3, unit="kg"
    )
    return made.id, flour


_BOTH = [service.MemberPortion(ALICE, 1), service.MemberPortion(BOB, 1)]


async def test_recipe_needs_adds_300_g_and_0_3_kg_of_one_ingredient_into_one_line(
    al: Al,
) -> None:
    rid, _ = await _bread(al)
    lines = service.recipe_needs(
        ingredients=await al.db.list_ingredients(HH, rid),
        yield_portions=1,
        overrides=await al.db.list_overrides(HH, rid),
        members=_BOTH,
        total_portions=2,
        recipe_id=rid,
    )
    assert len(lines) == 1
    q = lines[0].quantity
    assert q is not None
    assert q.unit == "g"
    assert float(q.amount) == pytest.approx(600)


async def test_a_swap_onto_a_food_the_recipe_already_has_joins_that_food_s_line(
    al: Al,
) -> None:
    rid, _ = await _bread(al)
    sugar = await service.add_manual_ingredient(
        al.db, HH, rid, "Sugar", amount=100, unit="g"
    )
    await _bob_set(
        al,
        rid,
        action="food",
        ingredient_id=sugar.id,
        food_id=FLOUR,
        amount=0.1,
        unit="kg",
    )
    lines = service.recipe_needs(
        ingredients=await al.db.list_ingredients(HH, rid),
        yield_portions=1,
        overrides=await al.db.list_overrides(HH, rid),
        members=[service.MemberPortion(BOB, 1)],
        total_portions=1,
        recipe_id=rid,
    )
    flour = [line for line in lines if line.food_id == FLOUR]
    assert len(flour) == 1
    q = flour[0].quantity
    assert q is not None
    assert q.unit == "kg"
    assert float(q.amount) == pytest.approx(0.4)


async def test_a_grocery_add_nets_the_stock_once_600_g_needed_500_g_in_stock(
    al: Al,
) -> None:
    rid, _ = await _bread(al)
    async with al.db.tx() as tx:
        listed = await service.foods.list_foods(service.FoodsStore(tx), HH)
    stock = [
        service.kitchen.Item(
            id="i-flour",
            household_id=HH,
            location_id="loc",
            kind="food",
            display_name="Flour",
            amount=500,
            unit="g",
            food_id=FLOUR,
        )
    ]
    result = await service.add_recipe_to_grocery(
        OWNER,
        household_id=HH,
        recipe_id=rid,
        store_id=STORE,
        portion_counts=[1, 1],
        total_portions=None,
        members=_BOTH,
        stock=stock,
        catalog=service.foods.effective_foods_from_listed(listed),
    )
    assert len(result.added) == 1
    assert (float(result.added[0].amount or 0), result.added[0].unit) == (
        pytest.approx(100),
        "g",
    )


async def test_a_cook_of_the_same_two_versions_reports_the_same_100_g_shortfall(
    al: Al,
) -> None:
    from foodable_api.domains.kitchen import service as kitchen_service
    from tests.domains.kitchen.conftest import FRIDGE

    rid, _ = await _bread(al)
    await kitchen_service.apply_movement(
        OWNER,
        kitchen_service.MovementInput(
            household_id=HH,
            food_id=FLOUR,
            delta=500,
            unit="g",
            reason="adjust",
            location_id=FRIDGE,
        ),
    )
    preview = await service.preview_cook_recipe(al.db, HH, rid, 2, _BOTH)
    done = await service.cook_recipe(
        OWNER, HH, rid, 2, members=_BOTH, actor_user_id=OWNER_ID
    )
    assert [(s.unit, s.amount) for s in done.shortfalls] == [("g", pytest.approx(100))]
    assert "100" in repr(preview)


async def _merge(al: Al, keep: str, drop: str) -> None:
    async with al.db.tx() as tx:
        await service.foods.merge_foods(service.FoodsStore(tx), HH, keep, drop)


async def _stew_adds(al: Al, adds: list[tuple[Food, float, str]]) -> str:
    made = await service.create_recipe(
        al.db, household_id=HH, creator_id=ALICE, name="Stew", yield_portions=2
    )
    for food, amount, unit in adds:
        await _bob_set(
            al, made.id, action="add", food_id=food.id, amount=amount, unit=unit
        )
    return made.id


async def test_merging_two_foods_one_person_added_leaves_one_row_with_the_sum(
    al: Al,
) -> None:
    green = await al.food("Green peas")
    rid = await _stew_adds(al, [(al.peas, 40, "g"), (green, 0.06, "kg")])
    await _merge(al, al.peas.id, green.id)
    assert [
        (r.food_id, float(cast(float, r.amount)), r.unit)
        for r in await al.db.list_overrides(HH, rid)
    ] == [(al.peas.id, 100, "g")]


async def test_merging_added_foods_whose_amounts_do_not_convert_keeps_the_kept_row(
    al: Al,
) -> None:
    green = await al.food("Green peas")
    rid = await _stew_adds(al, [(al.peas, 40, "g"), (green, 2, "each")])
    await _merge(al, al.peas.id, green.id)
    assert [
        (r.food_id, float(cast(float, r.amount)), r.unit)
        for r in await al.db.list_overrides(HH, rid)
    ] == [(al.peas.id, 40, "g")]


async def test_the_same_add_twice_is_one_row_and_one_need(al: Al) -> None:
    made = await service.create_recipe(
        al.db, household_id=HH, creator_id=ALICE, name="Stew", yield_portions=1
    )
    await service.add_manual_ingredient(
        al.db, HH, made.id, "Rice", amount=100, unit="g"
    )
    call: dict[str, Any] = {
        "household_id": HH,
        "recipe_id": made.id,
        "user_id": ALICE,
        "action": "add",
        "food_id": al.peas.id,
        "amount": 40,
        "unit": "g",
    }
    await service.set_recipe_variant(al.db, **call)
    await service.set_recipe_variant(al.db, **call)
    assert len(await al.db.list_overrides(HH, made.id)) == 1
    more: dict[str, Any] = {**call, "amount": 60}
    await service.set_recipe_variant(al.db, **more)
    other: dict[str, Any] = {**call, "user_id": BOB}
    await service.set_recipe_variant(al.db, **other)
    assert len(await al.db.list_overrides(HH, made.id)) == 2
    needs = service.recipe_needs(
        ingredients=await al.db.list_ingredients(HH, made.id),
        yield_portions=1,
        overrides=await al.db.list_overrides(HH, made.id),
        members=[service.MemberPortion(ALICE, 1)],
        total_portions=1,
        recipe_id=made.id,
    )
    peas = next(n for n in needs if n.display_name == "Peas")
    assert peas.quantity is not None
    assert (float(peas.quantity.amount), peas.quantity.unit) == (60, "g")


# ---- d3bb0311 recipe-import.test.ts "outcomeFromFetchFailure" and "source links"


@pytest.mark.parametrize(
    ("reason", "status"),
    [
        ("robots_disallowed", "robots_disallowed"),
        ("site_refused", "site_refused"),
        ("not_found", "not_found"),
        ("timeout", "timeout"),
        ("network_error", "timeout"),
        ("invalid_link", "invalid_link"),
        ("blocked_address", "invalid_link"),
        ("too_large", "no_recipe_on_page"),
        ("bad_content_type", "no_recipe_on_page"),
        ("http_error", "site_refused"),
        ("too_many_redirects", "site_refused"),
    ],
)
def test_a_fetch_failure_becomes_its_import_outcome(reason: str, status: str) -> None:
    assert service.outcome_from_fetch_failure(reason) == status


@pytest.mark.parametrize(
    "raw",
    [
        "javascript:alert(1)",
        " JavaScript:alert(1)",
        "data:text/html,<script>alert(1)</script>",
        "vbscript:msgbox(1)",
        "mailto:a@example.com",
        "",
        "   ",
    ],
)
def test_a_source_link_that_is_not_http_is_refused(raw: str) -> None:
    assert service.safe_source_url(raw) is None


def test_a_bare_source_host_gets_https_and_an_http_link_is_kept() -> None:
    bare = service.safe_source_url("example.com/soup")
    kept = service.safe_source_url("http://example.com/a")
    assert (bare and bare.href, kept and kept.href) == (
        "https://example.com/soup",
        "http://example.com/a",
    )


async def test_create_and_update_refuse_a_javascript_source(kitchen: RealDb) -> None:
    db = service.Db(OWNER)
    with pytest.raises(service.RecipeInputError):
        await service.create_recipe(
            db,
            household_id=HH,
            creator_id=OWNER_ID,
            name="Soup",
            yield_portions=2,
            source_url="javascript:alert(1)",
        )
    recipe = await service.create_recipe(
        db,
        household_id=HH,
        creator_id=OWNER_ID,
        name="Soup",
        yield_portions=2,
        source_url="example.com/soup",
    )
    assert recipe.source_url == "example.com/soup"
    with pytest.raises(service.RecipeInputError):
        await service.update_recipe(db, HH, recipe.id, source_url="javascript:alert(1)")


async def test_shared_text_links_large_eggs_to_the_eggs_food_without_renaming_it(
    kitchen: RealDb,
) -> None:
    result = await service.import_recipe_from_shared_text(
        OWNER,
        household_id=HH,
        creator_id=OWNER_ID,
        text="Omelette\n\n2 large eggs (beaten)\n\n1. Whisk and cook.",
    )
    assert result.status == "imported"
    assert result.recipe_id is not None
    lines = await service.Db(OWNER).list_ingredients(HH, result.recipe_id)
    assert [(i.food_id, i.display_name) for i in lines] == [(EGGS, "Eggs")]
    assert kitchen.scalar("select name from public.foods where id = %s", (EGGS,)) == (
        "Eggs"
    )
    assert (
        kitchen.scalar(
            "select count(*) from public.foods where household_id = %s "
            "and archived_at is null and name ilike '%%egg%%'",
            (HH,),
        )
        == 1
    )


# ----------------------------------------------------------------------------
# d3bb0311's ``domain/recipes.test.ts``: "deleteRecipe notifications", "drafts" and
# "editing a recipe's lines from the app" (its toTasteNote and measuredNote cases
# are still the web's own, in ``view/lib/recipes.test.ts``).
# ----------------------------------------------------------------------------


def _turn_on(real: RealDb, *users: str) -> None:
    for user in users:
        real.execute(
            "insert into public.notification_prefs "
            "(household_id, user_id, kind, enabled) values (%s, %s, 'recipe_changes', true)",
            (HOUSEHOLD_ID, user),
        )


def _told(real: RealDb) -> list[tuple[Any, ...]]:
    return real.rows(
        "select recipient_user_id::text, actor_user_id::text, kind, subject_kind, "
        "subject_id::text, payload from public.notifications order by recipient_user_id"
    )


async def _chili(db: service.Db) -> service.Recipe:
    return await service.create_recipe(
        db,
        household_id=HOUSEHOLD_ID,
        creator_id=ADMIN_ID,
        name="Beef chili",
        yield_portions=4,
    )


async def _delete(
    db: service.Db, recipe_id: str, user_id: str, *, is_owner: bool, notify: bool = True
) -> bool:
    from foodable_api.core.notify import notifier_for

    return await service.delete_recipe(
        db,
        HOUSEHOLD_ID,
        recipe_id,
        user_id,
        is_owner,
        notifier_for(OWNER, HOUSEHOLD_ID, user_id) if notify else None,
    )


async def test_removing_a_recipe_tells_the_others_who_have_it_on_never_the_remover(
    mentions: RealDb,
) -> None:
    _turn_on(mentions, OWNER_ID, ADMIN_ID)
    db = service.Db(OWNER)
    recipe = await _chili(db)
    assert await _delete(db, recipe.id, OWNER_ID, is_owner=True)
    # The owner has the kind on too, but is the one who acted; the member has not
    # turned it on.
    assert _told(mentions) == [
        (
            ADMIN_ID,
            OWNER_ID,
            "recipe_changes",
            "recipe",
            recipe.id,
            {"recipeName": "Beef chili"},
        )
    ]


async def test_the_payload_carries_the_recipe_s_name_as_it_stood_when_removed(
    mentions: RealDb,
) -> None:
    _turn_on(mentions, ADMIN_ID)
    db = service.Db(OWNER)
    recipe = await _chili(db)
    await service.update_recipe(db, HOUSEHOLD_ID, recipe.id, name="Chili")
    await _delete(db, recipe.id, OWNER_ID, is_owner=True)
    assert [row[5] for row in _told(mentions)] == [{"recipeName": "Chili"}]


async def test_members_who_have_recipe_changes_off_are_told_nothing(
    mentions: RealDb,
) -> None:
    db = service.Db(OWNER)
    recipe = await _chili(db)
    await _delete(db, recipe.id, OWNER_ID, is_owner=True)
    assert _told(mentions) == []


async def test_a_delete_that_is_refused_finds_no_recipe_or_fails_tells_nobody(
    mentions: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    _turn_on(mentions, OWNER_ID, ADMIN_ID)
    db = service.Db(OWNER)
    recipe = await _chili(db)
    with pytest.raises(service.RecipeForbiddenError):
        await _delete(db, recipe.id, MEMBER_ID, is_owner=False)
    assert not await _delete(
        db, "00000000-0000-4000-8000-0000000000ff", OWNER_ID, is_owner=True
    )

    async def down(_household_id: str, _recipe_id: str) -> bool:
        raise RuntimeError("database is down")

    monkeypatch.setattr(db, "delete_recipe", down)
    with pytest.raises(RuntimeError, match="database is down"):
        await _delete(db, recipe.id, OWNER_ID, is_owner=True)
    assert _told(mentions) == []


async def test_a_delete_with_no_notifier_is_the_delete_it_always_was(
    mentions: RealDb,
) -> None:
    db = service.Db(OWNER)
    recipe = await _chili(db)
    assert await _delete(db, recipe.id, ADMIN_ID, is_owner=False, notify=False)
    assert await db.get_recipe(HOUSEHOLD_ID, recipe.id) is None


# ---- drafts


async def _soup_draft(name: str = "Imported soup") -> service.Recipe:
    made = await service.import_recipe_from_text(
        OWNER,
        household_id=HOUSEHOLD_ID,
        creator_id=OWNER_ID,
        text="pasted",
        instructions="1. Simmer",
        instructions_given=True,
        name=name,
        lines=(service.ImportLine("Leek", 1, "g"),),
    )
    return made.recipe


async def _manual_food(name: str) -> Food:
    from foodable_api.core.db import run as run_tx
    from foodable_api.domains.foods import service as foods
    from foodable_api.domains.foods.repository import FoodsStore

    async with run_tx(OWNER) as tx:
        return await foods.find_or_create_manual_food(
            FoodsStore(tx), HOUSEHOLD_ID, "food", name
        )


async def test_a_draft_is_in_no_list_but_its_own_and_get_recipe_still_finds_it(
    mentions: RealDb,
) -> None:
    db = service.Db(OWNER)
    saved = await service.create_recipe(
        db,
        household_id=HOUSEHOLD_ID,
        creator_id=OWNER_ID,
        name="Hand-made",
        yield_portions=1,
    )
    assert saved.draft_expires_at is None
    draft = await _soup_draft()
    assert draft.verification == "unverified"
    assert [r.id for r in await db.list_recipes(HOUSEHOLD_ID)] == [saved.id]
    assert [r.id for r in await db.list_recipes(HOUSEHOLD_ID, "unverified")] == [
        draft.id
    ]
    found = await db.get_recipe(HOUSEHOLD_ID, draft.id)
    assert found is not None
    assert found.id == draft.id

    async def filtered(**f: Any) -> list[str]:
        rows = await service.list_recipes_filtered(
            db, HOUSEHOLD_ID, {}, [], service.RecipeListFilter(**f)
        )
        return [r.id for r in rows]

    assert await filtered() == [saved.id]
    assert await filtered(query="soup") == []
    assert draft.id not in await filtered(filters=("quick",))
    assert await filtered(verification="unverified") == [draft.id]
    assert await filtered(verification="verified") == [saved.id]


async def test_save_refuses_a_failing_check_with_what_is_left_and_passes_once_fixed(
    mentions: RealDb,
) -> None:
    db = service.Db(OWNER)
    draft = await _soup_draft()
    await service.update_recipe(db, HOUSEHOLD_ID, draft.id, instructions="")
    saved, _, problems, _ = await service.save_recipe_draft(db, HOUSEHOLD_ID, draft.id)
    assert not saved
    assert [p.message for p in problems] == ["Add the steps."]
    still = await db.get_recipe(HOUSEHOLD_ID, draft.id)
    assert still is not None
    assert still.verification == "unverified"
    await service.update_recipe(db, HOUSEHOLD_ID, draft.id, instructions="1. Simmer")
    assert (await service.save_recipe_draft(db, HOUSEHOLD_ID, draft.id))[0]
    assert [r.id for r in await db.list_recipes(HOUSEHOLD_ID)] == [draft.id]
    assert await db.list_recipes(HOUSEHOLD_ID, "unverified") == []


async def test_an_edit_that_would_break_a_saved_recipe_is_refused_on_every_base_path(
    mentions: RealDb,
) -> None:
    db = service.Db(OWNER)
    draft = await _soup_draft("Saved soup")
    await service.save_recipe_draft(db, HOUSEHOLD_ID, draft.id)
    [leek] = await db.list_ingredients(HOUSEHOLD_ID, draft.id)
    onion = await _manual_food("Onion")
    # Clearing the steps.
    with pytest.raises(service.RecipeEditBreaksCheckError) as steps:
        await service.update_recipe(db, HOUSEHOLD_ID, draft.id, instructions="")
    assert [p.code for p in steps.value.problems] == ["no_instructions"]
    assert "Add the steps." in str(steps.value)
    # An amount taken away with a note that is not "to taste".
    with pytest.raises(service.RecipeEditBreaksCheckError):
        await service.update_recipe_ingredient(
            db, HOUSEHOLD_ID, draft.id, leek.id, amount=None, note="sliced"
        )
    # A new line with no amount.
    with pytest.raises(service.RecipeEditBreaksCheckError):
        await service.add_ingredient_by_id(
            db, HOUSEHOLD_ID, draft.id, onion.id, amount=None, note="chopped"
        )
    # Taking out the last ingredient.
    with pytest.raises(service.RecipeEditBreaksCheckError):
        await service.remove_recipe_ingredient(db, HOUSEHOLD_ID, draft.id, leek.id)
    # Nothing was written.
    after = await db.get_recipe(HOUSEHOLD_ID, draft.id)
    assert after is not None
    assert (after.instructions, after.verification) == ("1. Simmer", "verified")
    assert await db.list_ingredients(HOUSEHOLD_ID, draft.id) == [leek]
    # An edit that adds no problem goes through.
    await service.swap_ingredient_food(
        db, HOUSEHOLD_ID, draft.id, leek.id, onion.id, amount=2, unit="g"
    )
    [line] = await db.list_ingredients(HOUSEHOLD_ID, draft.id)
    assert line.display_name == "Onion"


async def test_problems_a_saved_recipe_already_has_never_block_other_edits(
    mentions: RealDb,
) -> None:
    db = service.Db(OWNER)
    # Hand-made with no steps and no ingredients: two problems already.
    sketch = await service.create_recipe(
        db,
        household_id=HOUSEHOLD_ID,
        creator_id=OWNER_ID,
        name="Sketch",
        yield_portions=1,
    )
    renamed = await service.update_recipe(db, HOUSEHOLD_ID, sketch.id, name="Sketch 2")
    assert renamed.name == "Sketch 2"


async def test_a_draft_is_never_refused_and_an_edit_records_its_problems_instead(
    mentions: RealDb,
) -> None:
    db = service.Db(OWNER)
    draft = await _soup_draft()
    await service.update_recipe(db, HOUSEHOLD_ID, draft.id, instructions="")
    row = await db.get_import(HOUSEHOLD_ID, draft.id)
    assert row is not None
    assert [p.code for p in row.problems] == ["no_instructions"]


# ---- editing a recipe's lines from the app


async def _draft_with_leek(
    unresolved: tuple[str, ...] = (),
) -> tuple[service.Db, service.Recipe, service.Ingredient]:
    db = service.Db(OWNER)
    draft = await _soup_draft("Soup")
    row = await db.get_import(HOUSEHOLD_ID, draft.id)
    assert row is not None
    await db.upsert_import(dataclasses.replace(row, unresolved_lines=unresolved))
    [leek] = await db.list_ingredients(HOUSEHOLD_ID, draft.id)
    return db, draft, leek


async def _edit_line(
    db: service.Db, draft: service.Recipe, leek: service.Ingredient, **args: Any
) -> service.Ingredient:
    return await service.edit_recipe_ingredient(
        db, HOUSEHOLD_ID, draft.id, leek.id, **args
    )


async def test_an_amount_unit_and_note_change_and_an_amount_of_none_is_to_taste(
    mentions: RealDb,
) -> None:
    db, draft, leek = await _draft_with_leek()
    edited = await _edit_line(db, draft, leek, amount=3, unit="oz", note="sliced")
    assert (edited.quantity, edited.note) == (Quantity(3, "oz"), "sliced")
    taste = await _edit_line(db, draft, leek, amount=None, unit="oz", note=None)
    assert (taste.quantity, taste.note) == (None, "to taste")


async def test_naming_another_food_moves_the_line_and_its_own_name_changes_amounts(
    mentions: RealDb,
) -> None:
    db, draft, leek = await _draft_with_leek()
    same = await _edit_line(db, draft, leek, amount=2, unit="g", food_name="leek")
    assert same.food_id == leek.food_id
    onion = await _manual_food("Onion")
    by_id = await _edit_line(
        db, draft, leek, amount=4, unit="g", note="diced", food_id=onion.id
    )
    assert (by_id.food_id, by_id.display_name, by_id.quantity, by_id.note) == (
        onion.id,
        "Onion",
        Quantity(4, "g"),
        "diced",
    )
    by_name = await _edit_line(
        db, draft, leek, amount=1, unit="g", note=None, food_name="Shallot"
    )
    assert by_name.display_name == "Shallot"
    assert by_name.food_id != onion.id
    assert len(await db.list_ingredients(HOUSEHOLD_ID, draft.id)) == 1


async def test_a_new_name_like_a_catalog_food_asks_which_one_and_writes_nothing(
    mentions: RealDb,
) -> None:
    from foodable_api.domains.foods.service import SimilarFoodsError

    db, draft, leek = await _draft_with_leek()
    await _manual_food("Red onion")
    with pytest.raises(SimilarFoodsError):
        await _edit_line(
            db, draft, leek, amount=1, unit="g", food_name="Onion", on_similar="ask"
        )
    assert await db.list_ingredients(HOUSEHOLD_ID, draft.id) == [leek]


async def test_a_saved_recipe_refuses_a_line_edit_that_would_break_it(
    mentions: RealDb,
) -> None:
    db, draft, leek = await _draft_with_leek()
    await service.save_recipe_draft(db, HOUSEHOLD_ID, draft.id)
    with pytest.raises(service.RecipeEditBreaksCheckError):
        await _edit_line(db, draft, leek, amount=None, unit="g", note="sliced")
    assert await db.list_ingredients(HOUSEHOLD_ID, draft.id) == [leek]


async def test_a_swap_takes_the_note_with_it_so_a_saved_recipe_checks_the_new_note(
    mentions: RealDb,
) -> None:
    db, draft, leek = await _draft_with_leek()
    await service.save_recipe_draft(db, HOUSEHOLD_ID, draft.id)
    onion = await _manual_food("Onion")
    # The old note alone would pass; the new one with no amount and no
    # not-measured phrase must not slip through.
    with pytest.raises(service.RecipeEditBreaksCheckError):
        await _edit_line(db, draft, leek, amount=None, note="diced", food_id=onion.id)
    assert await db.list_ingredients(HOUSEHOLD_ID, draft.id) == [leek]
    taste = await _edit_line(
        db, draft, leek, amount=None, note="diced, to taste", food_id=onion.id
    )
    assert (taste.id, taste.food_id, taste.quantity, taste.note) == (
        leek.id,
        onion.id,
        None,
        "diced, to taste",
    )


async def test_a_swap_with_no_amount_keeps_the_line_s_amount_and_one_given_replaces_it(
    mentions: RealDb,
) -> None:
    db, draft, leek = await _draft_with_leek()
    onion = await _manual_food("Onion")
    kept = await _edit_line(db, draft, leek, food_id=onion.id)
    assert (kept.food_id, kept.display_name, kept.quantity) == (
        onion.id,
        "Onion",
        Quantity(1, "g"),
    )
    garlic = await _manual_food("Garlic")
    replaced = await _edit_line(db, draft, leek, amount=3, unit="oz", food_id=garlic.id)
    assert (replaced.food_id, replaced.quantity) == (garlic.id, Quantity(3, "oz"))
    # No food: the same patch as update_recipe_ingredient.
    patched = await _edit_line(db, draft, leek, note="peeled")
    assert (patched.quantity, patched.note) == (Quantity(3, "oz"), "peeled")


async def test_an_unreadable_line_is_added_as_an_ingredient_then_cleared(
    mentions: RealDb,
) -> None:
    db, draft, _ = await _draft_with_leek(("a pinch of love", "something else"))
    onion = await _manual_food("Onion")
    added = await service.resolve_line_as_ingredient(
        OWNER,
        HOUSEHOLD_ID,
        draft.id,
        "a pinch of love",
        food_id=onion.id,
        name=None,
        amount=2,
        unit="g",
        on_similar="create",
    )
    assert (added.display_name, added.quantity) == ("Onion", Quantity(2, "g"))
    row = await db.get_import(HOUSEHOLD_ID, draft.id)
    assert row is not None
    assert row.unresolved_lines == ("something else",)
    assert len(await db.list_ingredients(HOUSEHOLD_ID, draft.id)) == 2
    by_name = await service.resolve_line_as_ingredient(
        OWNER,
        HOUSEHOLD_ID,
        draft.id,
        "something else",
        food_id=None,
        name="Chives",
        amount=None,
        unit=None,
        on_similar="create",
    )
    assert (by_name.display_name, by_name.note) == ("Chives", "to taste")
    row = await db.get_import(HOUSEHOLD_ID, draft.id)
    assert row is not None
    assert row.unresolved_lines == ()


async def test_a_line_no_longer_unresolved_is_refused_before_anything_is_added(
    mentions: RealDb,
) -> None:
    db, draft, _ = await _draft_with_leek(("only line",))
    with pytest.raises(
        service.RecipeInputError, match=r"^That line is already handled\.$"
    ):
        await service.resolve_line_as_ingredient(
            OWNER,
            HOUSEHOLD_ID,
            draft.id,
            "another line",
            food_id=None,
            name="Chives",
            amount=None,
            unit=None,
            on_similar="create",
        )
    assert len(await db.list_ingredients(HOUSEHOLD_ID, draft.id)) == 1


# ----------------------------------------------------------------------------
# d3bb0311's ``domain/stock.test.ts``, "cooking for people with their own
# versions": the cook (and its preview) draw each listed person's version from
# the fridge; Mac is 400 g pasta and 200 g cheese for 4.
# ----------------------------------------------------------------------------


async def _stocked(al: Al) -> Food:
    from foodable_api.domains.kitchen import service as kitchen_service
    from tests.domains.kitchen.conftest import FRIDGE

    vegan = await al.food("Vegan cheese")
    for food_id in (al.pasta.food_id, al.cheese.food_id, vegan.id):
        assert food_id is not None
        await kitchen_service.apply_movement(
            OWNER,
            kitchen_service.MovementInput(
                household_id=HH,
                food_id=food_id,
                delta=1000,
                unit="g",
                reason="purchase",
                location_id=FRIDGE,
            ),
        )
    return vegan


def _left(real: RealDb, food_id: str | None) -> float:
    return float(
        real.scalar(
            "select coalesce(sum(amount), 0) from public.fridge_items where food_id = %s",
            (food_id,),
        )
    )


def _portions(**by: float) -> list[service.MemberPortion]:
    ids = {"alice": ALICE, "bob": BOB}
    return [service.MemberPortion(ids[k], v) for k, v in by.items()]


async def test_stock_is_deducted_by_each_listed_member_s_version(
    al: Al, kitchen: RealDb
) -> None:
    await _stocked(al)
    await al.set(ALICE, action="remove", ingredient_id=al.cheese.id)
    await al.set(BOB, action="amount", ingredient_id=al.pasta.id, amount=800, unit="g")
    done = await service.cook_recipe(
        OWNER, HH, al.recipe_id, 3, members=_portions(alice=1, bob=2)
    )
    assert done.shortfalls == []
    # Pasta: Alice 1/4 x 400, Bob 2/4 x 800. Cheese: Alice none, Bob 2/4 x 200.
    assert _left(kitchen, al.pasta.food_id) == 500
    assert _left(kitchen, al.cheese.food_id) == 900


async def test_portions_nobody_is_named_for_cook_the_base_and_a_swap_draws_its_own(
    al: Al, kitchen: RealDb
) -> None:
    vegan = await _stocked(al)
    await al.set(ALICE, action="food", ingredient_id=al.cheese.id, food_id=vegan.id)
    await service.cook_recipe(OWNER, HH, al.recipe_id, 4, members=_portions(alice=1))
    assert _left(kitchen, al.pasta.food_id) == 600
    assert _left(kitchen, al.cheese.food_id) == 850
    assert _left(kitchen, vegan.id) == 950


async def test_with_no_member_portions_the_base_is_cooked_as_before(
    al: Al, kitchen: RealDb
) -> None:
    await _stocked(al)
    await al.set(ALICE, action="remove", ingredient_id=al.cheese.id)
    await service.cook_recipe(OWNER, HH, al.recipe_id, 4)
    assert _left(kitchen, al.cheese.food_id) == 800


async def test_the_preview_plans_what_the_cook_takes_per_version_and_writes_nothing(
    al: Al, kitchen: RealDb
) -> None:
    vegan = await _stocked(al)
    await al.set(ALICE, action="remove", ingredient_id=al.cheese.id)
    await al.set(BOB, action="food", ingredient_id=al.cheese.id, food_id=vegan.id)
    members = _portions(alice=1, bob=2)
    stock = "select id::text, amount::float from public.fridge_items order by id"
    before = kitchen.rows(stock)
    preview = await service.preview_cook_recipe(al.db, HH, al.recipe_id, 3, members)
    assert kitchen.rows(stock) == before
    assert [(ln.display_name, ln.before - ln.after) for ln in preview.lines] == [
        ("Pasta", 300),
        ("Vegan cheese", 100),
    ]
    await service.cook_recipe(OWNER, HH, al.recipe_id, 3, members=members)
    assert _left(kitchen, al.pasta.food_id) == 700
    assert _left(kitchen, vegan.id) == 900
    assert _left(kitchen, al.cheese.food_id) == 1000


async def test_a_food_the_recipe_lists_twice_is_one_line_of_the_cook(
    al: Al, kitchen: RealDb
) -> None:
    await _stocked(al)
    await service.add_manual_ingredient(
        al.db, HH, al.recipe_id, "Cheese", amount=0.1, unit="kg"
    )
    preview = await service.preview_cook_recipe(al.db, HH, al.recipe_id, 4)
    assert [
        (ln.before, ln.before - ln.after)
        for ln in preview.lines
        if ln.display_name == "Cheese"
    ] == [(1000, 300)]
    await service.cook_recipe(OWNER, HH, al.recipe_id, 4)
    assert _left(kitchen, al.cheese.food_id) == 700


def test_a_recipe_ingredient_row_writes_its_food_id_and_no_nutrition() -> None:
    """d3bb0311 row-mappers.test.ts: no identity or nutrition snapshot is written."""
    food = "11111111-1111-4111-8111-111111111111"
    ingredient = service.ingredient_from_row(
        {
            "id": "r1",
            "household_id": "h1",
            "recipe_id": "rec1",
            "kind": "food",
            "display_name": "Lentils",
            "amount": 400,
            "unit": "g",
            "sort_order": 0,
            "food_id": food,
        }
    )
    assert ingredient.food_id == food
    row = service.ingredient_to_row(ingredient)
    assert row["food_id"] == food
    assert set(row) == {
        "id",
        "household_id",
        "recipe_id",
        "kind",
        "display_name",
        "amount",
        "unit",
        "food_id",
        "sort_order",
        "note",
    }


# ----------------------------------------------------------------------------
# d3bb0311's ``domain/usual-products.test.ts``: a plain food's products are one
# family. The usual product's figures read through, and the fridge, the cook,
# put-away and the grocery list treat any product of the family as the food.
# ----------------------------------------------------------------------------


_EGG_PRODUCT: dict[str, Any] = {
    "default_unit": "each",
    "calories": 140,
    "protein_g": 12,
    "carbs_g": 1,
    "fat_g": 10,
    "nutrition_source": "manual",
    "grams_per_each": 50,
}


async def _with_foods[T](fn: Callable[[FoodsStore], Awaitable[T]]) -> T:
    from foodable_api.core.db import run as run_tx

    async with run_tx(OWNER) as tx:
        return await fn(FoodsStore(tx))


async def _hen_eggs(**over: Any) -> Food:
    """The family's plain food (not the kitchen's own Eggs, which has a factor)."""
    return await _with_foods(
        lambda s: service.foods.insert_food(
            s, service.foods.new_food(HH, "food", "Hen eggs", **over)
        )
    )


async def _egg_product(plain: Food, name: str, **over: Any) -> Food:
    fields = {**_EGG_PRODUCT, **over}
    return await _with_foods(
        lambda s: service.foods.create_product(s, HH, plain.id, name, fields)
    )


async def _make_usual(plain: Food, product: Food) -> None:
    await _with_foods(
        lambda s: service.foods.set_usual_product(s, HH, plain.id, product.id)
    )


async def _catalog(*ids: str) -> dict[str, EffectiveFood]:
    return await _with_foods(lambda s: service.foods.effective_foods_by_ids(s, HH, ids))


async def _stock(
    food: Food,
    amount: float,
    unit: str,
    *,
    reason: str = "adjust",
    location_id: str | None = None,
    expires_on: str | None = None,
) -> Any:
    from foodable_api.domains.kitchen import service as kitchen_service
    from tests.domains.kitchen.conftest import FRIDGE

    return await kitchen_service.apply_movement(
        OWNER,
        kitchen_service.MovementInput(
            household_id=HH,
            food_id=food.id,
            delta=amount,
            unit=unit,
            reason=cast(Any, reason),
            location_id=location_id or (FRIDGE if amount > 0 else None),
            expires_on=expires_on,
        ),
    )


async def _fridge() -> tuple[list[Item], list[Any]]:
    from foodable_api.core.db import run as run_tx
    from foodable_api.domains.kitchen import repository as kitchen_repo
    from foodable_api.domains.kitchen import service as kitchen_service

    async with run_tx(OWNER) as tx:
        items = await kitchen_service.list_items(tx, HH)
        movements = [
            kitchen_service.movement_from_row(r)
            for r in await kitchen_repo.list_movements(tx, HH)
        ]
    return items, movements


async def _ledger_true(*family: Food) -> None:
    from foodable_api.domains.kitchen import service as kitchen_service

    items, movements = await _fridge()
    for food in family:
        assert kitchen_service.ledger_matches_stock(items, movements, food), food.name


async def _eggs_recipe(amount: float, unit: str, food: Food) -> Recipe:
    db = service.Db(OWNER)
    made = await service.create_recipe(
        db, household_id=HH, creator_id=OWNER_ID, name="Scramble", yield_portions=1
    )
    await service.add_ingredient_by_id(
        db, HH, made.id, food.id, amount=amount, unit=unit
    )
    return made


async def _ingredients(recipe: Recipe) -> list[Ingredient]:
    return await service.Db(OWNER).list_ingredients(HH, recipe.id)


def _stock_item(food: Food, amount: float, unit: str) -> Item:
    return Item(
        id="i-" + food.id,
        household_id=HH,
        location_id="l",
        kind="food",
        display_name=food.name,
        amount=amount,
        unit=unit,
        food_id=food.id,
    )


async def test_switching_the_usual_product_changes_the_recipe_s_macros(
    kitchen: RealDb,
) -> None:
    plain = await _hen_eggs()
    recipe = await _eggs_recipe(2, "each", plain)
    [line] = await _ingredients(recipe)
    catalog = await _catalog(plain.id)
    assert "nutrition" in service.ingredient_gap_kinds(line, catalog.get(plain.id))
    assert service.macros_for_person([line], 1, 1, catalog)["incomplete"] is True
    kirkland = await _egg_product(plain, "Kirkland Large Eggs")
    await _make_usual(plain, kirkland)
    with_kirkland = service.macros_for_person([line], 1, 1, await _catalog(plain.id))
    assert (with_kirkland["incomplete"], with_kirkland["calories"]) == (False, 140)
    great_value = await _egg_product(
        plain, "Great Value Eggs", calories=160, protein_g=14, grams_per_each=55
    )
    await _make_usual(plain, great_value)
    with_gv = service.macros_for_person([line], 1, 1, await _catalog(plain.id))
    assert (with_gv["calories"], with_gv["protein_g"]) == (176, 15.4)


async def test_a_fridge_product_covers_the_plain_need_while_another_is_the_usual(
    kitchen: RealDb,
) -> None:
    plain = await _hen_eggs()
    kirkland = await _egg_product(plain, "Kirkland")
    great_value = await _egg_product(plain, "Great Value")
    await _make_usual(plain, kirkland)
    catalog = await _catalog(plain.id, great_value.id)
    stock = [_stock_item(great_value, 12, "each")]
    tag = service.already_have_tag(Quantity(6, "each"), plain.id, stock, catalog)
    assert tag is not None
    assert tag.cover == "full"
    recipe = await _eggs_recipe(6, "each", plain)
    assert service.recipe_can_make_now(
        recipe, await _ingredients(recipe), stock, catalog
    )


async def test_family_conversion_uses_the_product_s_factor_else_the_plain_food_s(
    kitchen: RealDb,
) -> None:
    plain = await _hen_eggs(grams_per_each=50)
    with_factor = await _egg_product(plain, "Carton A", grams_per_each=55, calories=70)
    no_factor = await _egg_product(plain, "Carton B", grams_per_each=None, calories=70)
    catalog = await _catalog(plain.id, with_factor.id, no_factor.id)
    for held in (with_factor, no_factor):
        tag = service.already_have_tag(
            Quantity(100, "g"), plain.id, [_stock_item(held, 2, "each")], catalog
        )
        assert tag is not None, held.name
        assert tag.cover == "full", held.name


def test_the_aisle_is_suggested_from_a_line_of_another_family_member() -> None:
    from foodable_api.domains.kitchen import service as kitchen_service

    def section(id_: str, name: str, order: int, other: bool) -> Any:
        return kitchen_service.Section(id_, HH, "store-1", name, order, False, other)

    sections = [
        section("sec-dairy", "Dairy", 0, False),
        section("sec-other", "Other", 1, True),
    ]
    line = kitchen_service.line_from_row(
        {
            "id": "line-1",
            "household_id": HH,
            "store_id": "store-1",
            "section_id": "sec-dairy",
            "kind": "food",
            "display_name": "Kirkland Large Eggs",
            "amount": 1,
            "unit": "each",
            "food_id": "food-kirkland",
            "checked": False,
        }
    )
    found = kitchen_service.suggest_section(
        sections=sections,
        lines=[line],
        all_sections=sections,
        kind="food",
        food_id="food-eggs",
        display_name="Eggs",
        family_by_id={"food-kirkland": "food-eggs", "food-eggs": "food-eggs"},
    )
    assert found is not None
    assert found.id == "sec-dairy"


async def test_a_cook_draws_across_the_family_oldest_expiry_first_with_a_ledger_each(
    kitchen: RealDb,
) -> None:
    plain = await _hen_eggs(grams_per_each=50)
    kirkland = await _egg_product(plain, "Kirkland")
    great_value = await _egg_product(plain, "Great Value")
    await _stock(kirkland, 6, "each", expires_on="2026-12-01")
    await _stock(great_value, 4, "each", expires_on="2026-06-01")
    await _stock(plain, 2, "each")
    recipe = await _eggs_recipe(8, "each", plain)
    done = await service.cook_recipe(OWNER, HH, recipe.id, 1)
    assert done.shortfalls == []
    items, _ = await _fridge()
    left = {i.food_id: (i.amount, i.unit) for i in items}
    assert great_value.id not in left
    assert left[kirkland.id] == (2, "each")
    assert left[plain.id] == (2, "each")
    await _ledger_true(plain, kirkland, great_value)


async def test_a_cook_across_the_family_in_mixed_units_falls_short_of_nothing(
    kitchen: RealDb,
) -> None:
    plain = await _hen_eggs(default_unit="each", grams_per_each=50)
    loose = await _egg_product(
        plain, "Loose", default_unit="g", calories=1, grams_per_each=None
    )
    await _stock(loose, 150, "g")
    await _stock(plain, 2, "each")
    recipe = await _eggs_recipe(5, "each", plain)
    assert (await service.cook_recipe(OWNER, HH, recipe.id, 1)).shortfalls == []


async def test_a_cook_shortfall_is_in_the_need_s_unit(kitchen: RealDb) -> None:
    plain = await _hen_eggs()
    product = await _egg_product(plain, "Brand")
    await _stock(product, 2, "each")
    recipe = await _eggs_recipe(6, "each", plain)
    [short] = (await service.cook_recipe(OWNER, HH, recipe.id, 1)).shortfalls
    assert (short.amount, short.unit) == (4, "each")


async def test_a_single_food_cook_writes_one_movement(kitchen: RealDb) -> None:
    oats = await _with_foods(
        lambda s: service.foods.find_or_create_manual_food(s, HH, "food", "Oats")
    )
    await _stock(oats, 200, "g")
    recipe = await _eggs_recipe(50, "g", oats)
    await service.cook_recipe(OWNER, HH, recipe.id, 1)
    _, movements = await _fridge()
    cooked = [(m.food_id, m.delta, m.unit) for m in movements if m.reason == "cook"]
    assert cooked == [(oats.id, -50, "g")]


async def test_eating_one_item_touches_only_that_item(kitchen: RealDb) -> None:
    from foodable_api.domains.kitchen import service as kitchen_service

    plain = await _hen_eggs()
    kirkland = await _egg_product(plain, "Kirkland")
    first = await _stock(kirkland, 6, "each", reason="purchase")
    await _stock(kirkland, 4, "each", reason="purchase", expires_on="2027-01-01")
    await kitchen_service.eat(OWNER, HH, OWNER_ID, first.item.id, 1, None)
    items, _ = await _fridge()
    assert sorted(i.amount for i in items) == [4, 5]
    assert next(i for i in items if i.id == first.item.id).amount == 5


async def _egg_line(plain: Food) -> str:
    from foodable_api.domains.kitchen import service as kitchen_service

    added = await kitchen_service.add_line(
        OWNER, HH, kind="food", store_id=STORE, food_id=plain.id, amount=1, unit="each"
    )
    return added.line.id


async def _put_away(
    line_id: str, *, location_id: str | None, product: str | None = None
) -> Any:
    from foodable_api.domains.kitchen import service as kitchen_service

    choices = (
        {line_id: kitchen_service.LineChoice(product_food_id=product)}
        if product
        else None
    )
    [put] = await kitchen_service.put_away_lines(
        OWNER,
        HH,
        [line_id],
        location_id=location_id,
        choices=choices,
        restocked_on="2026-11-12",
    )
    return put


async def test_put_away_files_the_usual_product_unless_another_is_picked(
    kitchen: RealDb,
) -> None:
    from tests.domains.kitchen.conftest import FRIDGE

    plain = await _hen_eggs()
    kirkland = await _egg_product(plain, "Kirkland")
    great_value = await _egg_product(plain, "Great Value")
    await _make_usual(plain, kirkland)
    put = await _put_away(await _egg_line(plain), location_id=FRIDGE)
    assert put.product_food_id == kirkland.id
    items, _ = await _fridge()
    assert next(i for i in items if i.id == put.fridge_item_id).food_id == kirkland.id
    other = await _put_away(
        await _egg_line(plain), location_id=FRIDGE, product=great_value.id
    )
    assert other.product_food_id == great_value.id


async def test_put_away_with_no_usual_files_the_plain_food_and_refuses_another_family(
    kitchen: RealDb,
) -> None:
    from foodable_api.domains.kitchen import service as kitchen_service
    from tests.domains.kitchen.conftest import FRIDGE

    plain = await _hen_eggs()
    await _egg_product(plain, "Kirkland")
    put = await _put_away(await _egg_line(plain), location_id=FRIDGE)
    assert put.product_food_id == plain.id
    line_id = await _egg_line(plain)
    with pytest.raises(kitchen_service.StockInputError, match="not one of"):
        await _put_away(line_id, location_id=FRIDGE, product=MILK)
    still = kitchen.scalar(
        "select count(*) from public.grocery_lines where id = %s", (line_id,)
    )
    assert still == 1


async def test_a_take_in_grams_from_plain_stock_records_one_per_item_movement(
    kitchen: RealDb,
) -> None:
    plain = await _hen_eggs()
    kirkland = await _egg_product(plain, "Kirkland", grams_per_each=60)
    await _make_usual(plain, kirkland)
    await _stock(plain, 2, "each")
    await _stock(plain, -80, "g", reason="cook")
    items, movements = await _fridge()
    assert next(i for i in items if i.food_id == plain.id).amount == 0.7
    cooked = [(m.food_id, m.unit, m.delta) for m in movements if m.reason == "cook"]
    assert cooked == [(plain.id, "each", -1.3)]
    await _ledger_true(plain, kirkland)


async def test_setting_an_item_s_amount_uses_the_family_s_factors_and_keeps_the_ledger(
    kitchen: RealDb,
) -> None:
    from foodable_api.domains.kitchen import service as kitchen_service

    plain = await _hen_eggs(default_unit="each", grams_per_each=40)
    kirkland = await _egg_product(plain, "Kirkland", grams_per_each=60)
    await _make_usual(plain, kirkland)
    added = await _stock(plain, 2, "each")
    await kitchen_service.update_quantity(OWNER, HH, added.item.id, 50, "g")
    items, _ = await _fridge()
    item = next(i for i in items if i.id == added.item.id)
    assert (item.amount, item.unit) == (1.3, "each")
    await _ledger_true(plain, kirkland)


async def test_a_per_item_cook_movement_is_the_item_s_actual_change(
    kitchen: RealDb,
) -> None:
    plain = await _hen_eggs(default_unit="g", grams_per_each=60)
    loose = await _egg_product(
        plain, "Loose grams", default_unit="g", calories=1, grams_per_each=None
    )
    await _stock(loose, 333, "g")
    recipe = await _eggs_recipe(2, "each", plain)
    await _make_usual(plain, loose)
    await service.cook_recipe(OWNER, HH, recipe.id, 1)
    items, movements = await _fridge()
    item = next(i for i in items if i.food_id == loose.id)
    cook = next(m for m in movements if m.reason == "cook" and m.food_id == loose.id)
    assert cook.delta == round(item.amount - 333, 1)
    await _ledger_true(plain, loose)


async def test_put_away_files_where_the_food_already_sits_before_the_first_place(
    kitchen: RealDb,
) -> None:
    from tests.domains.kitchen.conftest import FRIDGE, PANTRY

    plain = await _hen_eggs()
    kirkland = await _egg_product(plain, "Kirkland")
    await _make_usual(plain, kirkland)
    await _stock(plain, 6, "each", location_id=PANTRY)
    put = await _put_away(await _egg_line(plain), location_id=None)
    items, _ = await _fridge()
    placed = next(i for i in items if i.id == put.fridge_item_id).location_id
    assert placed == PANTRY != FRIDGE


async def test_make_now_and_the_allergen_filter_read_the_usual_product(
    kitchen: RealDb,
) -> None:
    plain = await _hen_eggs()
    kirkland = await _egg_product(plain, "Kirkland", allergens=["peanut"])
    await _make_usual(plain, kirkland)
    recipe = await _eggs_recipe(2, "each", plain)
    catalog = await _catalog(plain.id)
    stock = [_stock_item(plain, 100, "g")]
    lines = await _ingredients(recipe)
    peanut = service.SafeFor(allergens=[("peanut", None)], dislikes=[])
    assert service.recipe_can_make_now(recipe, lines, stock, catalog)
    assert not service.recipe_is_safe_for(lines, catalog, peanut)
    db = service.Db(OWNER)
    can = await service.list_recipes_filtered(
        db, HH, catalog, stock, service.RecipeListFilter(can_make_now=True)
    )
    assert recipe.id in [r.id for r in can]
    safe = await service.list_recipes_filtered(
        db, HH, catalog, stock, service.RecipeListFilter(safe_for=peanut)
    )
    assert recipe.id not in [r.id for r in safe]


async def test_the_grocery_allergen_warning_reads_the_usual_product(
    kitchen: RealDb,
) -> None:
    from foodable_api.domains.kitchen import service as kitchen_service

    plain = await _hen_eggs()
    kirkland = await _egg_product(plain, "Kirkland", allergens=["peanut"])
    await _make_usual(plain, kirkland)
    allergens = (await _catalog(plain.id))[plain.id].food.allergens
    bob = kitchen_service.AllergenMember("Bob", None, [("peanut", None)])
    match = kitchen_service.match_allergens("Eggs", [bob], allergens)
    assert match is not None
    assert match != "unknown"
    warning = kitchen_service.allergen_warning("Eggs", [bob], allergens)
    assert warning is not None
    assert warning != kitchen_service.UNKNOWN_ALLERGEN_TEXT


async def test_a_recipe_put_on_the_list_lands_in_the_aisle_of_a_family_line(
    kitchen: RealDb,
) -> None:
    from tests.domains.kitchen.conftest import PRODUCE

    plain = await _hen_eggs()
    kirkland = await _egg_product(plain, "Kirkland")
    kitchen.execute(
        "insert into public.grocery_lines (id, household_id, store_id, section_id, kind, "
        "display_name, amount, unit, food_id, checked, source) values "
        "(gen_random_uuid(), %s, %s, %s, 'food', 'Kirkland Large Eggs', 1, 'each', %s, "
        "false, 'manual')",
        (HH, STORE, PRODUCE, kirkland.id),
    )
    recipe = await _eggs_recipe(6, "each", plain)
    added = await service.add_recipe_to_grocery(
        OWNER,
        household_id=HH,
        recipe_id=recipe.id,
        store_id=STORE,
        portion_counts=[1],
        total_portions=None,
        members=[],
        stock=[],
        catalog=await _catalog(plain.id),
    )
    assert [line.section_id for line in added.added] == [PRODUCE]


@pytest.mark.parametrize("eggs", [0.1, 1, 2, 5, 5.6])
async def test_a_per_item_take_keeps_the_ledger_in_the_product_s_default_unit(
    kitchen: RealDb, eggs: float
) -> None:
    plain = await _hen_eggs()
    kirkland = await _egg_product(plain, "Kirkland", grams_per_each=60)
    await _make_usual(plain, kirkland)
    await _stock(kirkland, 333, "g")
    await _stock(plain, -eggs, "each", reason="cook")
    _, movements = await _fridge()
    cook = next(m for m in movements if m.reason == "cook")
    assert (cook.food_id, cook.unit) == (kirkland.id, "each")
    await _ledger_true(plain, kirkland)


async def test_a_take_that_rounds_away_leaves_the_item_and_reports_a_shortfall(
    kitchen: RealDb,
) -> None:
    plain = await _hen_eggs()
    kirkland = await _egg_product(plain, "Kirkland", grams_per_each=60)
    await _make_usual(plain, kirkland)
    await _stock(plain, 2, "each")
    took = await _stock(plain, -3, "g", reason="cook")
    assert len(took.movements) == 1
    assert took.movement.delta == 0
    assert took.shortfall is not None
    assert (took.shortfall.food_id, took.shortfall.amount, took.shortfall.unit) == (
        plain.id,
        3,
        "g",
    )
    items, _ = await _fridge()
    item = next(i for i in items if i.food_id == plain.id)
    assert (item.amount, item.unit) == (2, "each")
    await _ledger_true(plain)


# ----------------------------------------------------------------------------
# d3bb0311 plan.test.ts "week plan notifications" and "repeating plans", against
# the real database and the real notifier: Alice (the owner) acts, Bob (the admin)
# and Carol (the member) are told when they have the kind on.
# ----------------------------------------------------------------------------


def _kind_on(real: RealDb, *user_ids: str) -> None:
    for user_id in user_ids:
        real.execute(
            "insert into public.notification_prefs (household_id, user_id, kind, "
            "enabled) values (%s, %s, 'week_plan_changes', true)",
            (HH, user_id),
        )


def _plan_told(real: RealDb) -> list[dict[str, Any]]:
    return [
        {
            "recipient": r[0],
            "kind": r[1],
            "actor": r[2],
            "subject_kind": r[3],
            "subject_id": r[4],
            "payload": r[5],
        }
        for r in real.rows(
            "select recipient_user_id::text, kind, actor_user_id::text, "
            "subject_kind, subject_id::text, payload from public.notifications "
            "where kind = 'week_plan_changes' order by created_at, id"
        )
    ]


def _alice_tells() -> Any:
    from foodable_api.core.notify import notifier_for

    return notifier_for(OWNER, HH, ALICE)


class _NoName(service.Db):
    async def get_recipe(self, household_id: str, recipe_id: str) -> Any:
        raise RuntimeError("statement timeout")


async def _unplan(k: Kitchen, plan_id: str, **kw: Any) -> bool:
    db = kw.pop("db", k.db)
    store = kw.pop("store", k.store)
    return await service.unplan_recipe(store, db, HH, plan_id, **kw)


async def _move(k: Kitchen, plan: RecipePlan, **kw: Any) -> Any:
    db = kw.pop("db", k.db)
    return await service.move_planned_recipe(k.store, db, HH, plan, **kw)


async def test_planning_tells_the_others_who_have_it_on_never_the_planner(
    k: Kitchen, kitchen: RealDb
) -> None:
    _kind_on(kitchen, ALICE, BOB)
    await k.plan(notify=_alice_tells())
    rows = _plan_told(kitchen)
    assert [r["recipient"] for r in rows] == [BOB]
    assert rows[0]["actor"] == ALICE
    assert (rows[0]["subject_kind"], rows[0]["subject_id"]) == ("recipe", k.chili.id)
    assert rows[0]["payload"] == {
        "recipeName": "Beef chili",
        "date": "2026-11-13",
        "slot": "dinner",
        "change": "planned",
    }


async def test_members_who_have_the_plan_kind_off_get_nothing(
    k: Kitchen, kitchen: RealDb
) -> None:
    await k.plan(notify=_alice_tells())
    assert _plan_told(kitchen) == []


async def test_planning_the_same_recipe_day_and_slot_again_sends_nothing(
    k: Kitchen, kitchen: RealDb
) -> None:
    _kind_on(kitchen, BOB)
    await k.plan(notify=_alice_tells())
    again = await k.plan(notify=_alice_tells())
    assert again is not None
    assert again.already_planned is True
    assert len(_plan_told(kitchen)) == 1


async def test_a_plan_that_is_refused_or_finds_no_recipe_sends_nothing(
    k: Kitchen, kitchen: RealDb
) -> None:
    _kind_on(kitchen, BOB)
    with pytest.raises(service.PlanInputError, match=r"Pick today or a later day\."):
        await k.plan(day="2026-11-11", notify=_alice_tells())
    assert await k.plan(recipe_id=_UUID_NONE, notify=_alice_tells()) is None

    class _Down(service.PlanStore):
        async def add_plan(self, **_: Any) -> Any:
            raise RuntimeError("database is down")

    with pytest.raises(RuntimeError, match="database is down"):
        await service.plan_recipe(
            _Down(k.db),
            household_id=HH,
            recipe_id=k.chili.id,
            recipe_name=k.chili.name,
            recipe_is_draft=False,
            recipe_yield=4,
            day="2026-11-13",
            slot="dinner",
            servings=None,
            repeat=None,
            days=None,
            member_ids=None,
            member_portions=None,
            today=TODAY,
            created_by=ALICE,
            notify=_alice_tells(),
        )
    assert _plan_told(kitchen) == []


async def test_unplanning_removes_the_entry_and_tells_the_others_its_name_and_day(
    k: Kitchen, kitchen: RealDb
) -> None:
    _kind_on(kitchen, ALICE, BOB)
    planned = await k.plan()
    assert planned is not None
    assert await _unplan(k, planned.plan.id, notify=_alice_tells()) is True
    assert await k.store.get_plan(HH, planned.plan.id) is None
    rows = _plan_told(kitchen)
    assert [r["recipient"] for r in rows] == [BOB]
    assert (rows[0]["subject_kind"], rows[0]["subject_id"]) == ("recipe", k.chili.id)
    assert rows[0]["payload"] == {
        "recipeName": "Beef chili",
        "date": "2026-11-13",
        "slot": "dinner",
        "change": "unplanned",
    }


async def test_an_unplan_whose_name_lookup_fails_still_unplans_unnamed(
    k: Kitchen, kitchen: RealDb
) -> None:
    _kind_on(kitchen, ALICE, BOB)
    planned = await k.plan()
    assert planned is not None
    assert (
        await _unplan(k, planned.plan.id, db=_NoName(OWNER), notify=_alice_tells())
        is True
    )
    assert await k.store.get_plan(HH, planned.plan.id) is None
    rows = _plan_told(kitchen)
    assert [r["recipient"] for r in rows] == [BOB]
    assert rows[0]["payload"]["recipeName"] is None
    assert rows[0]["payload"]["change"] == "unplanned"


async def test_an_unplan_given_the_recipe_s_name_does_not_read_the_recipe(
    k: Kitchen, kitchen: RealDb
) -> None:
    _kind_on(kitchen, ALICE, BOB)
    planned = await k.plan()
    assert planned is not None
    assert (
        await _unplan(
            k,
            planned.plan.id,
            db=_NoName(OWNER),
            notify=_alice_tells(),
            recipe_name="Beef chili",
        )
        is True
    )
    assert _plan_told(kitchen)[0]["payload"]["recipeName"] == "Beef chili"


async def test_a_move_to_another_day_or_meal_tells_where_it_was_and_where_it_is(
    k: Kitchen, kitchen: RealDb
) -> None:
    _kind_on(kitchen, ALICE, BOB)
    planned = await k.plan()
    assert planned is not None
    moved = await _move(
        k, planned.plan, day="2026-11-14", slot="lunch", notify=_alice_tells()
    )
    assert moved is not None
    assert moved.already_planned is False
    assert (moved.plan.date, moved.plan.slot) == ("2026-11-14", "lunch")
    rows = _plan_told(kitchen)
    assert [r["recipient"] for r in rows] == [BOB]
    assert rows[0]["subject_id"] == k.chili.id
    assert rows[0]["payload"] == {
        "recipeName": "Beef chili",
        "change": "moved",
        "date": "2026-11-14",
        "slot": "lunch",
        "fromDate": "2026-11-13",
        "fromSlot": "dinner",
    }


async def test_a_move_that_only_changes_servings_sends_nothing(
    k: Kitchen, kitchen: RealDb
) -> None:
    _kind_on(kitchen, ALICE, BOB)
    planned = await k.plan()
    assert planned is not None
    p = planned.plan
    moved = await _move(
        k, p, day=p.date, slot=p.slot, servings=6, notify=_alice_tells()
    )
    assert moved is not None
    assert moved.plan.servings == 6
    assert _plan_told(kitchen) == []


async def test_a_move_refuses_servings_on_a_plan_for_named_people_and_still_moves(
    k: Kitchen, kitchen: RealDb
) -> None:
    _kind_on(kitchen, ALICE, BOB)
    planned = await k.plan(member_ids=[ALICE], member_portions={ALICE: 2})
    assert planned is not None
    p = planned.plan
    assert p.servings == 2
    with pytest.raises(
        service.PlanInputError,
        match=r"This plan is for named people; change their portions instead\.",
    ):
        await _move(k, p, day=p.date, slot=p.slot, servings=5, notify=_alice_tells())
    held = await k.store.get_plan(HH, p.id)
    assert held is not None
    assert held.servings == 2
    moved = await _move(k, p, day="2026-11-14", slot="lunch", notify=_alice_tells())
    assert moved is not None
    assert (moved.plan.date, moved.plan.member_ids, moved.plan.servings) == (
        "2026-11-14",
        (ALICE,),
        2,
    )


async def test_a_move_onto_the_same_recipe_already_there_moves_nothing_and_sends_nothing(
    k: Kitchen, kitchen: RealDb
) -> None:
    _kind_on(kitchen, ALICE, BOB)
    first = await k.plan(servings=2)
    second = await k.plan(day="2026-11-14", servings=3)
    assert first is not None
    assert second is not None
    before = len(_plan_told(kitchen))
    out = await _move(
        k,
        second.plan,
        day=first.plan.date,
        slot=first.plan.slot,
        servings=9,
        notify=_alice_tells(),
    )
    assert out is not None
    assert out.already_planned is True
    assert out.plan == first.plan
    assert [(p.id, p.date, p.servings) for p in await k.all()] == [
        (first.plan.id, first.plan.date, 2),
        (second.plan.id, "2026-11-14", 3),
    ]
    assert len(_plan_told(kitchen)) == before


async def test_a_move_whose_name_lookup_fails_still_moves_and_a_missing_plan_sends_nothing(
    k: Kitchen, kitchen: RealDb
) -> None:
    _kind_on(kitchen, ALICE, BOB)
    planned = await k.plan()
    assert planned is not None
    moved = await _move(
        k,
        planned.plan,
        db=_NoName(OWNER),
        day="2026-11-14",
        slot="dinner",
        notify=_alice_tells(),
    )
    assert moved is not None
    assert moved.plan.date == "2026-11-14"
    gone = dataclasses.replace(planned.plan, id="00000000-0000-4000-8000-00000000abcd")
    assert (
        await _move(
            k,
            gone,
            db=_NoName(OWNER),
            day="2026-11-15",
            slot="dinner",
            notify=_alice_tells(),
        )
        is None
    )
    rows = _plan_told(kitchen)
    assert len(rows) == 1
    assert rows[0]["payload"]["recipeName"] is None


async def test_unplanning_an_entry_that_is_not_there_is_false_and_sends_nothing(
    k: Kitchen, kitchen: RealDb
) -> None:
    _kind_on(kitchen, BOB)
    assert (
        await _unplan(k, "00000000-0000-4000-8000-00000000abcd", notify=_alice_tells())
        is False
    )
    assert _plan_told(kitchen) == []


async def test_an_unplan_whose_delete_fails_sends_nothing(
    k: Kitchen, kitchen: RealDb
) -> None:
    _kind_on(kitchen, BOB)
    planned = await k.plan()
    assert planned is not None

    class _Down(service.PlanStore):
        async def remove_plan(self, household_id: str, plan_id: str) -> bool:
            raise RuntimeError("database is down")

    with pytest.raises(RuntimeError, match="database is down"):
        await _unplan(k, planned.plan.id, store=_Down(k.db), notify=_alice_tells())
    assert _plan_told(kitchen) == []


async def test_an_unplan_with_no_notify_only_removes_the_entry(k: Kitchen) -> None:
    planned = await k.plan()
    assert planned is not None
    assert await _unplan(k, planned.plan.id) is True
    assert await k.store.get_plan(HH, planned.plan.id) is None


# ---- "repeating plans": weekdays from Thursday the 12th, unless a case says


async def _repeat(k: Kitchen, **over: Any) -> service.Planned | None:
    return await k.plan(**{"day": "2026-11-12", "repeat": "weekdays", **over})


async def _week(k: Kitchen) -> list[RecipePlan]:
    return await k.store.list_plans(HH, "2026-11-12", "2026-11-19")


def _day_of(plan_id: str, day: str) -> str:
    return plan_id.replace("2026-11-12", day)


async def test_a_repeat_started_over_a_one_off_comes_back_as_its_next_day(
    k: Kitchen,
) -> None:
    await k.store.add_plan(
        household_id=HH, recipe_id=k.chili.id, day="2026-11-12", slot="dinner",
        servings=3, created_by=ALICE,
    )  # fmt: skip
    out = await _repeat(k, repeat="daily", servings=2)
    assert out is not None
    assert out.already_planned is False
    assert (out.plan.date, out.plan.slot, out.plan.servings) == (
        "2026-11-13", "dinner", 2)  # fmt: skip
    assert out.plan.rule_id is not None
    [thursday] = await k.store.list_plans(HH, "2026-11-12", "2026-11-12")
    # The one-off holds the day with its own servings.
    assert (thursday.servings, thursday.rule_id) == (3, None)


async def test_a_repeat_with_a_one_off_on_every_day_it_covers_is_the_first_one_off(
    k: Kitchen, kitchen: RealDb
) -> None:
    kitchen.execute(
        "insert into public.recipe_plans (household_id, recipe_id, date, slot, "
        "servings, created_by) select %s, %s, d::date, 'dinner', 3, %s "
        "from generate_series('2026-11-12'::date, '2026-11-12'::date + 399, "
        "'1 day') as d",
        (HH, k.chili.id, ALICE),
    )
    out = await _repeat(k, repeat="daily", servings=2)
    assert out is not None
    assert (out.plan.date, out.plan.servings, out.plan.rule_id) == (
        "2026-11-12", 3, None)  # fmt: skip


async def test_a_repeat_is_one_stored_rule_and_comes_back_as_its_first_day(
    k: Kitchen,
) -> None:
    out = await _repeat(k)
    assert out is not None
    assert out.already_planned is False
    assert (out.plan.date, out.plan.slot, out.plan.servings) == (
        "2026-11-12", "dinner", 4)  # fmt: skip
    assert re.fullmatch(r"rule:[0-9a-f-]{36}:2026-11-12", out.plan.id)
    assert [p.date for p in await _week(k)] == [
        "2026-11-12",
        "2026-11-13",
        "2026-11-16",
        "2026-11-17",
        "2026-11-18",
        "2026-11-19",
    ]
    assert len(await k.store.list_rules(HH)) == 1


async def test_a_repeat_s_first_day_is_the_first_day_its_pattern_names(
    k: Kitchen,
) -> None:
    # The 14th is a Saturday: the first weekday is Monday the 16th.
    out = await _repeat(k, day="2026-11-14")
    assert out is not None
    assert out.plan.date == "2026-11-16"


async def test_the_same_repeat_twice_is_one_repeat_and_a_different_one_another(
    k: Kitchen,
) -> None:
    await _repeat(k)
    again = await _repeat(k, servings=9)
    assert again is not None
    assert again.already_planned is True
    assert len(await k.store.list_rules(HH)) == 1
    other = await _repeat(k, repeat="days", days=[0, 6])
    assert other is not None
    assert other.already_planned is False
    assert len(await k.store.list_rules(HH)) == 2


async def test_asking_again_for_a_repeat_running_from_an_earlier_day_is_already_planned(
    k: Kitchen,
) -> None:
    await _repeat(k)
    later = await _repeat(k, day="2026-11-16")
    assert later is not None
    assert (later.already_planned, later.plan.date) == (True, "2026-11-16")
    assert len(await k.store.list_rules(HH)) == 1
    weekly = await _repeat(k, slot="lunch", repeat="weekly", day="2026-11-17")
    again = await _repeat(k, slot="lunch", repeat="weekly", day="2026-11-24")
    assert weekly is not None
    assert again is not None
    assert weekly.already_planned is False
    assert (again.already_planned, again.plan.date) == (True, "2026-11-24")
    assert len(await k.store.list_rules(HH)) == 2


async def test_asking_again_for_a_running_repeat_from_a_day_taken_off_plans_it_once(
    k: Kitchen,
) -> None:
    await _repeat(k)
    [rule_] = await k.store.list_rules(HH)
    assert await k.store.remove_plan(HH, f"rule:{rule_.id}:2026-11-17") is True
    again = await _repeat(k, day="2026-11-17")
    assert again is not None
    assert (again.already_planned, again.plan.date, again.plan.rule_id) == (
        False, "2026-11-17", None)  # fmt: skip
    tuesday = await k.store.list_plans(HH, "2026-11-17", "2026-11-17")
    assert [p.id for p in tuesday] == [again.plan.id]
    assert len(await k.store.list_rules(HH)) == 1
    third = await _repeat(k, day="2026-11-17")
    assert third is not None
    assert (third.already_planned, third.plan.id) == (True, again.plan.id)


async def test_a_repeat_over_days_another_repeat_shows_is_refused_by_name(
    k: Kitchen,
) -> None:
    await _repeat(k)
    for over, message in [
        (
            {"repeat": "daily"},
            "Beef chili is already planned at dinner on Mon, Tue, Wed, Thu and Fri "
            "by the repeat on weekdays. End that series first, or pick other days.",
        ),
        (
            {"repeat": "weekly", "day": "2026-11-19"},
            "Beef chili is already planned at dinner on Thu by the repeat on "
            "weekdays. End that series first, or pick other days.",
        ),
        (
            {"repeat": "days", "days": [5, 6]},
            "Beef chili is already planned at dinner on Fri by the repeat on "
            "weekdays. End that series first, or pick other days.",
        ),
    ]:
        with pytest.raises(service.PlanRepeatOverlapError) as caught:
            await _repeat(k, **over)
        assert str(caught.value) == message
    assert len(await k.store.list_rules(HH)) == 1
    lunch = await _repeat(k, slot="lunch")
    assert lunch is not None
    assert lunch.already_planned is False
    first = next(r for r in await k.store.list_rules(HH) if r.slot == "dinner")
    await k.store.end_rule_before(HH, first.id, "2026-11-17")
    nxt = await _repeat(k, repeat="daily", day="2026-11-17")
    assert nxt is not None
    assert nxt.plan.rule_id != first.id


async def test_planning_a_repeat_again_after_its_series_ended_names_its_last_day(
    k: Kitchen,
) -> None:
    await _repeat(k)
    [first] = await k.store.list_rules(HH)
    await k.store.end_rule_before(HH, first.id, "2026-11-17")
    with pytest.raises(service.PlanRepeatOverlapError) as ended:
        await _repeat(k)
    assert str(ended.value) == (
        "Beef chili still repeats at dinner until Mon, Nov 16. Pick a start after "
        "that, or other days."
    )
    live = await _repeat(k, slot="lunch")
    assert live is not None
    assert live.already_planned is False
    with pytest.raises(service.PlanRepeatOverlapError) as running:
        await _repeat(k, slot="lunch", repeat="daily")
    assert str(running.value) == (
        "Beef chili is already planned at lunch on Mon, Tue, Wed, Thu and Fri by the "
        "repeat on weekdays. End that series first, or pick other days."
    )


async def test_a_repeat_s_result_is_its_own_first_day_whatever_came_before(
    k: Kitchen,
) -> None:
    weekly = await _repeat(k, repeat="weekly", servings=2)
    weekend = await _repeat(k, repeat="days", days=[0, 6], servings=1)
    assert weekly is not None
    assert weekend is not None
    assert weekend.already_planned is False
    assert weekend.plan.rule_id != weekly.plan.rule_id
    assert (weekend.plan.date, weekend.plan.servings) == ("2026-11-14", 1)
    # Removing the series it shows ends that repeat and no other.
    assert await _unplan(k, weekend.plan.id, scope="series") is True
    assert [r.repeat for r in await k.store.list_rules(HH)] == ["weekly"]


async def test_a_one_off_and_a_daily_repeat_give_the_day_the_same_servings_either_way(
    k: Kitchen, kitchen: RealDb
) -> None:
    async def servings_on_14() -> list[float]:
        return [p.servings for p in await k.store.list_plans(HH, "2026-11-14", "2026-11-14")]  # fmt: skip

    await _repeat(k, repeat="once", day="2026-11-14", servings=2)
    await _repeat(k, repeat="daily", servings=2)
    assert await servings_on_14() == [2]
    kitchen.execute("delete from public.recipe_plans")
    kitchen.execute("delete from public.plan_rules")
    await _repeat(k, repeat="daily", servings=2)
    again = await _repeat(k, repeat="once", day="2026-11-14", servings=2)
    assert again is not None
    assert again.already_planned is True
    assert await servings_on_14() == [2]


async def test_a_repeat_at_the_end_of_the_calendar_plans_its_last_days_or_has_none(
    k: Kitchen,
) -> None:
    daily = await _repeat(k, repeat="daily", day="9999-12-30")
    assert daily is not None
    assert daily.plan.date == "9999-12-30"
    # 9999-12-30 is a Thursday and the 31st a Friday: no Monday is left.
    with pytest.raises(service.PlanInputError, match="no day before the calendar ends"):
        await _repeat(k, slot="lunch", repeat="days", days=[1], day="9999-12-30")
    assert len(await k.store.list_rules(HH)) == 1


async def test_planning_once_on_a_day_a_repeat_covers_is_that_plan(
    k: Kitchen,
) -> None:
    repeated = await _repeat(k)
    once = await _repeat(k, repeat="once")
    assert repeated is not None
    assert once is not None
    assert (once.already_planned, once.plan.id) == (True, repeated.plan.id)


async def test_pick_days_needs_weekdays_and_weekdays_go_with_pick_days_only(
    k: Kitchen,
) -> None:
    for over in (
        {"repeat": "days"},
        {"repeat": "days", "days": [7]},
        {"repeat": "weekly", "days": [1]},
        {"repeat": "monthly"},
    ):
        with pytest.raises(service.PlanInputError):
            await _repeat(k, **over)
    picked = await _repeat(k, repeat="days", days=[4, 1, 4])
    assert picked is not None
    assert picked.already_planned is False
    assert (await k.store.list_rules(HH))[0].days == (1, 4)
    with pytest.raises(service.PlanInputError, match=r"Pick today or a later day\."):
        await _repeat(k, day="2026-11-11")


async def test_a_new_repeat_tells_the_others_once_and_one_already_there_tells_nobody(
    k: Kitchen, kitchen: RealDb
) -> None:
    _kind_on(kitchen, BOB)
    await _repeat(k, notify=_alice_tells())
    await _repeat(k, notify=_alice_tells())
    rows = _plan_told(kitchen)
    assert len(rows) == 1
    assert {
        key: rows[0]["payload"][key] for key in ("recipeName", "change", "date")
    } == {"recipeName": "Beef chili", "change": "planned", "date": "2026-11-12"}


async def test_removing_one_day_skips_it_keeps_the_rest_and_tells_like_an_unplan(
    k: Kitchen, kitchen: RealDb
) -> None:
    _kind_on(kitchen, BOB)
    out = await _repeat(k)
    assert out is not None
    day = _day_of(out.plan.id, "2026-11-13")
    assert await _unplan(k, day, notify=_alice_tells()) is True
    assert [p.date for p in await _week(k)] == [
        "2026-11-12",
        "2026-11-16",
        "2026-11-17",
        "2026-11-18",
        "2026-11-19",
    ]
    assert [r["payload"] for r in _plan_told(kitchen)] == [
        {
            "recipeName": "Beef chili",
            "change": "unplanned",
            "date": "2026-11-13",
            "slot": "dinner",
        }
    ]
    # The day is gone: a second removal finds nothing.
    assert await _unplan(k, day, notify=_alice_tells()) is False


async def test_removing_the_series_ends_it_the_day_before_and_tells_the_others_once(
    k: Kitchen, kitchen: RealDb
) -> None:
    _kind_on(kitchen, BOB)
    out = await _repeat(k)
    assert out is not None
    day = _day_of(out.plan.id, "2026-11-17")
    assert await _unplan(k, day, notify=_alice_tells(), scope="series") is True
    assert [p.date for p in await _week(k)] == [
        "2026-11-12",
        "2026-11-13",
        "2026-11-16",
    ]
    ended = await k.store.get_rule(HH, day.split(":")[1])
    assert ended is not None
    assert ended.ends_on == "2026-11-16"
    rows = _plan_told(kitchen)
    assert len(rows) == 1
    assert (rows[0]["payload"]["change"], rows[0]["payload"]["date"]) == (
        "unplanned", "2026-11-17")  # fmt: skip


async def test_a_new_repeat_says_how_it_repeats_and_a_plan_made_once_does_not(
    k: Kitchen, kitchen: RealDb
) -> None:
    _kind_on(kitchen, BOB)
    await _repeat(k, notify=_alice_tells())
    await _repeat(k, repeat="days", days=[6, 0], notify=_alice_tells())
    await _repeat(
        k, repeat="once", day="2026-11-21", slot="lunch", notify=_alice_tells()
    )
    await _repeat(
        k, repeat="weekly", slot="snack", day="2026-11-13", notify=_alice_tells()
    )
    payloads = sorted(
        (r["payload"] for r in _plan_told(kitchen)), key=lambda p: p["date"]
    )
    assert [(p.get("repeat"), p.get("days")) for p in payloads] == [
        ("weekdays", None),
        ("weekly", None),
        ("days", [0, 6]),
        (None, None),
    ]


async def test_removing_the_series_says_it_was_the_series_and_removing_a_day_does_not(
    k: Kitchen, kitchen: RealDb
) -> None:
    _kind_on(kitchen, BOB)
    out = await _repeat(k)
    assert out is not None
    await _unplan(k, _day_of(out.plan.id, "2026-11-13"), notify=_alice_tells())
    await _unplan(
        k, _day_of(out.plan.id, "2026-11-17"), notify=_alice_tells(), scope="series"
    )
    payloads = sorted(
        (r["payload"] for r in _plan_told(kitchen)), key=lambda p: p["date"]
    )
    assert [(p["date"], p.get("scope")) for p in payloads] == [
        ("2026-11-13", None),
        ("2026-11-17", "series"),
    ]


async def test_a_repeat_day_moved_onto_another_day_of_it_is_already_planned(
    k: Kitchen,
) -> None:
    await _repeat(k, repeat="daily", servings=2)
    thursday, friday = await k.store.list_plans(HH, "2026-11-12", "2026-11-13")
    out = await _move(k, thursday, day="2026-11-13", slot="dinner", servings=6)
    assert out is not None
    assert (out.plan, out.already_planned) == (friday, True)
    assert friday.servings == 2
    [rule_] = await k.store.list_rules(HH)
    assert rule_.skipped_on == ()
    assert [
        (p.id, p.servings)
        for p in await k.store.list_plans(HH, "2026-11-12", "2026-11-13")
    ] == [(thursday.id, 2), (friday.id, 2)]


async def test_a_one_off_moved_onto_a_day_of_a_repeat_is_already_planned(
    k: Kitchen,
) -> None:
    await _repeat(k, repeat="daily", servings=2)
    lunch = await _repeat(k, repeat="once", slot="lunch", day="2026-11-14", servings=5)
    assert lunch is not None
    out = await _move(k, lunch.plan, day="2026-11-14", slot="dinner")
    assert out is not None
    assert out.already_planned is True
    assert (out.plan.date, out.plan.slot, out.plan.servings) == (
        "2026-11-14", "dinner", 2)  # fmt: skip
    assert out.plan.rule_id is not None
    kept = await k.store.get_plan(HH, lunch.plan.id)
    assert kept is not None
    assert kept.slot == "lunch"
    assert (await k.store.list_rules(HH))[0].skipped_on == ()


async def test_a_repeat_day_moved_onto_a_one_off_of_the_recipe_stays_on_its_repeat(
    k: Kitchen,
) -> None:
    await _repeat(k, repeat="weekly", servings=2)
    saturday = await _repeat(k, repeat="once", day="2026-11-14", servings=5)
    assert saturday is not None
    [thursday] = await k.store.list_plans(HH, "2026-11-12", "2026-11-12")
    out = await _move(k, thursday, day="2026-11-14", slot="dinner")
    assert out is not None
    assert (out.plan, out.already_planned) == (saturday.plan, True)
    assert (await k.store.list_rules(HH))[0].skipped_on == ()
    assert await k.store.get_plan(HH, thursday.id) is not None


async def test_a_repeat_day_moved_to_a_free_day_skips_it_and_plans_a_one_off(
    k: Kitchen,
) -> None:
    await _repeat(k, repeat="weekly", servings=2)
    [thursday] = await k.store.list_plans(HH, "2026-11-12", "2026-11-12")
    out = await _move(k, thursday, day="2026-11-14", slot="dinner")
    assert out is not None
    assert out.already_planned is False
    assert (out.plan.date, out.plan.servings, out.plan.rule_id) == (
        "2026-11-14", 2, None)  # fmt: skip
    assert (await k.store.list_rules(HH))[0].skipped_on == ("2026-11-12",)


async def test_planning_once_on_a_repeat_s_day_with_other_servings_writes_nothing(
    k: Kitchen,
) -> None:
    repeated = await _repeat(k, repeat="daily", servings=2)
    once = await _repeat(k, repeat="once", day="2026-11-14", servings=7)
    assert repeated is not None
    assert once is not None
    assert once.already_planned is True
    assert (once.plan.date, once.plan.servings) == ("2026-11-14", 2)
    assert once.plan.rule_id == repeated.plan.rule_id
    assert (await k.store.list_rules(HH))[0].skipped_on == ()
    assert [
        p.servings for p in await k.store.list_plans(HH, "2026-11-14", "2026-11-14")
    ] == [2]


async def test_add_plan_on_a_repeat_s_day_answers_that_day_and_takes_nothing_from_it(
    k: Kitchen,
) -> None:
    await _repeat(k, repeat="daily", servings=2)
    there = await k.store.add_plan(
        household_id=HH, recipe_id=k.chili.id, day="2026-11-14", slot="dinner",
        servings=7,
    )  # fmt: skip
    assert there is not None
    assert (there.date, there.servings) == ("2026-11-14", 2)
    assert there.rule_id is not None
    assert (await k.store.list_rules(HH))[0].skipped_on == ()
    lunch = await k.store.add_plan(
        household_id=HH, recipe_id=k.chili.id, day="2026-11-14", slot="lunch",
        servings=7,
    )  # fmt: skip
    assert lunch is not None
    assert (lunch.slot, lunch.servings, lunch.rule_id) == ("lunch", 7, None)


async def test_a_repeat_s_day_id_names_the_same_plan_in_any_letter_case(
    k: Kitchen,
) -> None:
    planned = await _repeat(k, repeat="daily")
    assert planned is not None
    rule_id = planned.plan.id.split(":")[1]
    upper = planned.plan.id.replace(rule_id, rule_id.upper())
    found = await k.store.get_plan(HH, upper)
    assert found is not None
    assert found.id == planned.plan.id


async def test_the_series_of_a_plan_that_does_not_repeat_is_refused_and_nothing_goes(
    k: Kitchen,
) -> None:
    one = await _repeat(k, repeat="once")
    assert one is not None
    with pytest.raises(service.PlanInputError):
        await _unplan(k, one.plan.id, scope="series")
    assert await k.store.get_plan(HH, one.plan.id) is not None


async def test_moving_one_day_of_a_repeat_tells_where_it_was_and_where_it_is(
    k: Kitchen, kitchen: RealDb
) -> None:
    _kind_on(kitchen, BOB)
    out = await _repeat(k)
    assert out is not None
    day = await k.store.get_plan(HH, _day_of(out.plan.id, "2026-11-13"))
    assert day is not None
    moved = await _move(k, day, day="2026-11-14", slot="lunch", notify=_alice_tells())
    assert moved is not None
    assert moved.already_planned is False
    assert (moved.plan.date, moved.plan.slot) == ("2026-11-14", "lunch")
    assert [f"{p.date} {p.slot}" for p in await _week(k)] == [
        "2026-11-12 dinner",
        "2026-11-14 lunch",
        "2026-11-16 dinner",
        "2026-11-17 dinner",
        "2026-11-18 dinner",
        "2026-11-19 dinner",
    ]
    payload = _plan_told(kitchen)[0]["payload"]
    assert (payload["change"], payload["date"], payload["fromDate"]) == (
        "moved", "2026-11-14", "2026-11-13")  # fmt: skip


# ---- the plan notice's dismiss scope and its unknown flag (C261)


async def _daily_omelettes(k: Kitchen) -> str:
    await service.add_ingredient_by_id(
        k.db, HH, k.chili.id, EGGS, amount=4, unit="each"
    )
    rule_ = await k.store.add_rule(
        household_id=HH, recipe_id=k.chili.id, slot="dinner", servings=2,
        starts_on="2026-11-13", repeat="daily",
    )  # fmt: skip
    assert rule_ is not None
    return rule_.id


async def test_one_dismiss_of_a_repeat_s_plan_notice_covers_the_repeat_s_week(
    k: Kitchen, kitchen: RealDb
) -> None:
    rule_id = await _daily_omelettes(k)
    [notice] = await service.open_plan_notices(OWNER, HH, "2026-11-13")
    # The ISO week (from Monday the 9th) of the first day that needs eggs.
    assert notice.params["dismissScope"] == f"{rule_id}:2026-11-09"
    kitchen.execute(
        "insert into public.notice_dismissals (household_id, code, subject_kind, "
        "subject_id, related_key, dismissed_by) values (%s, %s, %s, %s, %s, %s)",
        (HH, notice.code, notice.subject_kind, notice.subject_id,
         notice.params["dismissScope"], ALICE),
    )  # fmt: skip
    assert await _open_plan_notices("2026-11-13") == []
    # Saturday the 14th is the same week: still dismissed.
    assert await _open_plan_notices("2026-11-14") == []
    # Monday the 16th starts the repeat's next week: the notice is back.
    assert await _open_plan_notices("2026-11-16") == [EGGS]


async def test_stock_that_cannot_be_counted_makes_the_plan_notice_unknown(
    k: Kitchen,
) -> None:
    from foodable_api.domains.kitchen import service as kitchen_service
    from tests.domains.kitchen.conftest import FRIDGE

    await _daily_omelettes(k)
    [counted] = await service.open_plan_notices(OWNER, HH, "2026-11-13")
    assert counted.params["unknown"] == "no"
    assert service.plan_missing_sentence(counted).startswith("Eggs")
    # 200 ml of eggs: eggs have no density, so the ml cannot be held against each.
    await kitchen_service.apply_movement(
        OWNER,
        kitchen_service.MovementInput(
            household_id=HH, food_id=EGGS, delta=200, unit="ml", reason="adjust",
            location_id=FRIDGE,
        ),
    )  # fmt: skip
    [unknown] = await service.open_plan_notices(OWNER, HH, "2026-11-13")
    assert unknown.params["unknown"] == "yes"
    assert service.plan_missing_sentence(unknown).startswith(
        "Eggs: can't tell how much you have"
    )
