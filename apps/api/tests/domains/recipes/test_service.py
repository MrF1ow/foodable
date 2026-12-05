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

import ast
import json
import random
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import psycopg
import pytest

from foodable_api.core import safe_fetch
from foodable_api.core.js_number import number_to_string
from foodable_api.domains.foods.service import EffectiveFood, Food, normalize_food_name
from foodable_api.domains.kitchen.service import Item
from foodable_api.domains.recipes import service
from foodable_api.domains.recipes.service import Ingredient, Quantity, Recipe
from tests.core.conftest import ADMIN_ID, HOUSEHOLD_ID, MEMBER_ID, OWNER_ID, RealDb
from tests.domains.kitchen.conftest import EGGS, FLOUR, MILK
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
    folder = SERVER_DIR / "src/domain/fixtures/captions"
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
    root = SERVER_DIR / "src/domain/fixtures" / folder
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
    page = SERVER_DIR / "src/domain/fixtures/social/tiktok-video.html"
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
