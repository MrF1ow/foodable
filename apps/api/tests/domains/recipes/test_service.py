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
- Twin databases: a sequence the api runs leaves a recipe, its ingredients, a
  person's version, a portion and a draft, and a draft expires 7 days after it
  was made on either server."""

from __future__ import annotations

import ast
import asyncio
import contextvars
import dataclasses
import itertools
import json
import random
import uuid
from collections.abc import (
    AsyncIterator,
    Awaitable,
    Callable,
    Coroutine,
    Iterator,
    Sequence,
)
from dataclasses import dataclass
from datetime import timedelta
from pathlib import Path
from typing import Any, cast

import psycopg
import pytest

from foodable_api.core import clock, flags, food_source, recipe_follow, safe_fetch
from foodable_api.core.auth.site_sessions import create_session
from foodable_api.core.db import run
from foodable_api.core.errors import ApiError, Code
from foodable_api.core.js_number import number_to_string
from foodable_api.domains.foods import service as foods_service
from foodable_api.domains.foods.repository import FoodsStore
from foodable_api.domains.foods.service import EffectiveFood, Food, normalize_food_name
from foodable_api.domains.kitchen import service as kitchen
from foodable_api.domains.kitchen.service import Item
from foodable_api.domains.recipes import schemas, service
from foodable_api.domains.recipes.service import (
    Ingredient,
    IngredientRow,
    MissingReading,
    Quantity,
    Recipe,
)
from tests.core.conftest import (
    ADMIN_ID,
    HOUSEHOLD_ID,
    MEMBER_ID,
    OTHER_HOUSEHOLD_ID,
    OWNER_ID,
    RealDb,
    auth_app,
    seed_household,
    served,
)
from tests.domains.foods.conftest import (
    COPY_NOT_WHOLE,
    EGG_OFF,
    recorded_statements,
    seed_import_copy,
    set_strict_macros,
    table_state,
)
from tests.domains.kitchen.conftest import (
    EGGS,
    FLOUR,
    FOREIGN_FOOD,
    FRIDGE,
    MILK,
    ROLL,
    SECOND_STORE,
    STORE,
)
from tests.domains.kitchen.conftest import (
    call_tool as call_kitchen_tool,
)
from tests.domains.kitchen.test_service import (
    _merge_foods as merge_foods_tool,  # pyright: ignore[reportPrivateUsage]
)
from tests.domains.recipes.conftest import (
    OWNER,
    Twins,
    api_step,
    household_has_foods,
    plan_day,
    recipe_rows,
    today,
    ts_steps,
)
from tests.domains.recipes.test_routes import (
    _log as log_recipe,  # pyright: ignore[reportPrivateUsage]
)
from tests.domains.recipes.test_routes import (
    _seed,  # pyright: ignore[reportPrivateUsage]
    omelette,
)
from tests.domains.recipes.test_routes import (
    _stock as stock_into_kitchen,  # pyright: ignore[reportPrivateUsage]
)
from tests.domains.recipes.test_routes import (
    call as call_route,
)
from tests.domains.recipes.test_tools import call_tool, failed
from tests.domains.recipes.test_tools import text as tool_text
from tests.support.bun_eval import SERVER_DIR, bun_eval
from tests.support.fake_net import FakeNet, response
from tests.support.ingredient_corpus import CORPUS
from tests.support.mention_inputs import CASES as INPUTS
from tests.support.missing_list_oracle import code_answer, oracle, random_household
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


def test_a_food_held_by_a_fallback_counts_by_the_fallback_s_numbers() -> None:
    # 200 g of a food whose only numbers are the Open Food Facts ones it keeps
    # (143 kcal per 100 g): 286 kcal; without the fallback it has none.
    held = _macro_food(
        "eggs",
        fallback_off_code="0123456789012",
        fallback_off=food_source.off_fallback_row(EGG_OFF, "0123456789012"),
    )
    bare = dataclasses.replace(held, fallback_off_code=None, fallback_off=None)
    line = [_line("eggs", 200, "g")]
    resolved = foods_service.effective_food(held, {held.id: held})
    macros = service.macros_for_person(line, 1, 1, {"eggs": resolved})
    assert (macros["calories"], macros["protein_g"], macros["incomplete"]) == (
        286,
        25.2,
        False,
    )
    unresolved = foods_service.effective_food(bare, {bare.id: bare})
    assert service.macros_for_person(line, 1, 1, {"eggs": unresolved})["incomplete"]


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
            "op": "import",
            "name": "Pancakes",
            "yield": 4,
            "text": "Pancakes\n2 eggs\n250 ml milk",
            "lines": [
                {"name": "eggs", "amount": 2, "unit": "each", "food": EGGS},
                {"name": "milk", "amount": 250, "unit": "ml", "food": MILK},
            ],
        },
        # A portion of nothing is refused.
        {"op": "portion", "recipe": "Omelette", "portions": 0},
    ]


async def test_a_sequence_through_the_api_leaves_a_recipe_a_version_a_portion_and_a_draft(
    twins: Twins,
) -> None:
    steps = _steps()
    results = [await api_step(step) for step in steps]
    assert results[:-1] == ["ok"] * (len(steps) - 1), results
    assert results[-1] != "ok"  # a portion of nothing is refused
    rows = recipe_rows(twins.mixed.owner_url)
    assert {k: len(v) for k, v in rows.items()} == {
        "recipes": 2,
        "ingredients": 4,
        "portions": 1,
        "versions": 1,
        "imports": 1,
    }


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
# The subtitles the TikTok fixture's page points at, and the transcript they make.
_TIKTOK_SUBTITLES = "https://v16-webapp.tiktokcdn.com/foo/tiktok.vtt"
_TIKTOK_VTT = (
    "WEBVTT\n\n1\n00:00:01.000 --> 00:00:03.000\nBoil the pasta\n\n"
    "2\n00:00:03.000 --> 00:00:05.000\nToss it with butter\n"
)
_TIKTOK_TRANSCRIPT = "Boil the pasta\nToss it with butter"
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


@pytest.fixture
def _tiktok_subtitles(_tiktok_page: None) -> Iterator[None]:
    """The TikTok page with the subtitles it points at, so the import reads a
    transcript (the twins' recorded run has none)."""
    _PAGES[_TIKTOK_SUBTITLES] = {"ok": True, "body": _TIKTOK_VTT}
    yield
    del _PAGES[_TIKTOK_SUBTITLES]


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


def _strict_with_numbers(real: RealDb) -> None:
    """``strict-macros`` on, and the household's foods with all four macros: a line a
    food stands on is not held for numbers, so what is left to say is the lines that
    were not found."""
    real.execute(
        "update public.foods set calories = 100, protein_g = 1, carbs_g = 1, "
        "fat_g = 1, nutrition_source = 'manual'"
    )
    set_strict_macros(real, True)


# What each step of ``_IMPORTS`` answers: status, recipe name, verification, from
# memory, no remembered-until, source, reader failure, unresolved lines, the problems'
# codes and the message, with ``strict-macros`` on. Eggs and Milk are the household's,
# so the lines that name them are placed; a measured line no food of the household
# stands on (and the household has no copy of Open Food Facts here) is left in the
# draft as not found, and a draft with no line left to place has no ingredient.
_ANSWERS: list[list[Any]] = [
    ['unverified_needs_review', 'Tomato & Egg Soup', 'unverified', False, True, ['website', 'https://soup.example/recipe', 'soup.example'], None, ['200g flour 100g sugar'], ['unresolved_lines'], 'Imported as a draft: 1 line needs checking.'],
    ['duplicate', 'Tomato & Egg Soup', 'unverified', False, True, ['website', 'https://soup.example/recipe', 'soup.example'], None, [], ['unresolved_lines'], 'You already imported this.'],
    ['site_refused', None, None, False, True, ['website', 'https://refuses.example/r', 'refuses.example'], None, [], [], 'The site refused the request. Paste the recipe instead.'],
    ['site_refused', None, None, True, False, ['website', 'https://refuses.example/r', 'refuses.example'], None, [], [], 'This site refused Foodable recently. Paste the recipe instead.'],
    ['not_found', None, None, False, True, ['website', 'https://gone.example/r', 'gone.example'], None, [], [], "That page doesn't exist anymore."],
    ['not_found', None, None, True, False, ['website', 'https://gone.example/r', 'gone.example'], None, [], [], "That page doesn't exist anymore."],
    ['not_found', None, None, False, True, ['website', 'https://gone.example/forever', 'gone.example'], None, [], [], "That page doesn't exist anymore."],
    ['unverified_needs_review', 'Fried rice', 'unverified', False, True, ['instagram', 'https://www.instagram.com/p/ABC', 'Instagram'], None, ['1 cup rice'], ['unresolved_lines', 'no_instructions'], 'Imported as a draft: 1 line needs checking.'],
    ['unverified_needs_review', 'Garlic butter pasta', 'unverified', False, True, ['tiktok', 'https://www.tiktok.com/@chef/video/123', 'TikTok'], None, ['2 cups pasta', '2 tbsp butter'], ['no_ingredients', 'unresolved_lines', 'unresolved_lines'], 'Imported as a draft: 2 lines need checking.'],
    ['unverified_needs_review', 'Toast', 'unverified', False, True, ['website', 'https://refuses.example/r', 'refuses.example'], None, ['2 slices bread'], ['no_ingredients', 'unresolved_lines', 'no_instructions'], 'Imported as a draft: 1 line needs checking.'],
    ['paste_needed', None, None, False, True, ['instagram', 'https://www.instagram.com/p/NOPE', 'Instagram'], None, [], [], 'Paste the Instagram caption below.'],
    ['invalid_link', None, None, False, True, None, None, [], [], "That doesn't look like a web link."],
]  # fmt: skip


@pytest.mark.usefixtures("_tiktok_subtitles")
async def test_link_imports_answer_in_the_order_given_and_remember_what_refused_them(
    kitchen: RealDb,
) -> None:
    _strict_with_numbers(kitchen)
    answers = [await _api_import(step) for step in _IMPORTS]
    assert answers == _ANSWERS
    assert [o[0] for o in answers] == [
        "unverified_needs_review", "duplicate", "site_refused", "site_refused",
        "not_found", "not_found", "not_found", "unverified_needs_review",
        "unverified_needs_review", "unverified_needs_review", "paste_needed",
        "invalid_link",
    ]  # fmt: skip
    assert [o[3] for o in answers][2:6] == [False, True, False, True]
    memory = _memory_rows(kitchen.owner_url)
    # A refusal is remembered on the host that refused and the link's own; 404 for
    # 30 days, 410 for good; the TikTok reader's read is recorded.
    assert [r[:3] for r in memory["refusals"]] == [
        ("cdn.refuses.example", 403, 7), ("refuses.example", 403, 7)
    ]  # fmt: skip
    assert [(r[1], r[2], r[3]) for r in memory["dead"]] == [
        ("https://gone.example/forever", 410, None), ("https://gone.example/r", 404, 30)
    ]  # fmt: skip
    assert memory["readers"] == [("tiktok", True, False, None)]


@pytest.mark.usefixtures("_tiktok_subtitles")
async def test_link_imports_leave_the_recipes_lines_and_import_rows_they_made(
    kitchen: RealDb,
) -> None:
    _strict_with_numbers(kitchen)
    for step in _IMPORTS:
        await _api_import(step)
    owner = OWNER_ID
    assert recipe_rows(kitchen.owner_url) == {
        "recipes": [
            ("Fried rice", 1.0, "unverified", [], owner, 7),
            ("Garlic butter pasta", 1.0, "unverified", [], owner, 7),
            ("Toast", 1.0, "unverified", [], owner, 7),
            ("Tomato & Egg Soup", 4.0, "unverified", [], owner, 7),
        ],
        # Eggs and Milk are placed; "salt to taste" has no amount, so it makes a food;
        # the other measured lines (rice, pasta, butter, bread) are in the drafts'
        # unresolved lines, not here, and no food was made for them.
        "ingredients": [
            ("Fried rice", "Eggs", 2.0, "each", "Eggs", 0, None),
            ("Tomato & Egg Soup", "Eggs", 2.0, "each", "Eggs", 0, None),
            ("Tomato & Egg Soup", "Milk", 250.0, "ml", "Milk", 1, None),
            ("Tomato & Egg Soup", "salt", None, None, "salt", 2, "to taste"),
        ],
        "portions": [],
        "versions": [],
        "imports": [
            (
                "Fried rice",
                "instagram",
                "https://www.instagram.com/p/ABC",
                "Fried rice\n2 eggs\n1 cup rice",
            ),
            (
                "Garlic butter pasta",
                "tiktok",
                "https://www.tiktok.com/@chef/video/123",
                "Garlic butter pasta\n\nIngredients:\n2 cups pasta\n2 tbsp butter\n\n"
                "Directions:\n1. Boil pasta\n2. Toss with butter",
            ),
            (
                "Toast",
                "website",
                "https://refuses.example/r",
                "Toast\n2 slices bread",
            ),
            ("Tomato & Egg Soup", "website", "https://soup.example/recipe", None),
        ],
    }
    assert [
        (
            r[0],
            r[4],
            r[5],
            json.loads(r[7]),
            [(p["code"], p.get("reason")) for p in json.loads(r[8])],
        )
        for r in _memory_rows(kitchen.owner_url)["import_rows"]
    ] == [
        (
            "Fried rice",
            "pasted",
            None,
            ["1 cup rice"],
            [("unresolved_lines", "not_found"), ("no_instructions", None)],
        ),
        (
            "Garlic butter pasta",
            "read",
            _TIKTOK_TRANSCRIPT,
            ["2 cups pasta", "2 tbsp butter"],
            [
                ("no_ingredients", None),
                ("unresolved_lines", "not_found"),
                ("unresolved_lines", "not_found"),
            ],
        ),
        (
            "Toast",
            "pasted",
            None,
            ["2 slices bread"],
            [
                ("no_ingredients", None),
                ("unresolved_lines", "not_found"),
                ("no_instructions", None),
            ],
        ),
        (
            "Tomato & Egg Soup",
            None,
            None,
            ["200g flour 100g sugar"],
            [("unresolved_lines", None)],
        ),
    ]


async def test_shared_text_imports_a_recipe_and_leaves_the_line_it_did_not_find(
    kitchen: RealDb,
) -> None:
    _strict_with_numbers(kitchen)
    texts = ["Shakshuka\n4 eggs\n1 can tomatoes\n1. Simmer", "just words", "  "]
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
    # The eggs are the household's; no food of the household and no copy of Open Food
    # Facts stands on "1 can tomatoes", so the draft keeps that line as not found.
    words = (
        "This caption doesn't contain a recipe. If it's in the photos, type it in or "
        "send a screenshot to your agent."
    )
    assert by_api == [
        ["unverified_needs_review", "Shakshuka", "Imported as a draft: 1 line needs checking."],
        ["no_recipe_in_text", None, words],
        ["no_recipe_in_text", None, words],
    ]  # fmt: skip
    rows = recipe_rows(kitchen.owner_url)
    assert rows["recipes"] == [("Shakshuka", 1.0, "unverified", [], OWNER_ID, 7)]
    assert rows["ingredients"] == [("Shakshuka", "Eggs", 4.0, "each", "Eggs", 0, None)]
    assert rows["imports"] == [
        ("Shakshuka", "text", None, "Shakshuka\n4 eggs\n1 can tomatoes\n1. Simmer")
    ]
    [row] = _memory_rows(kitchen.owner_url)["import_rows"]
    assert (row[4], row[6], json.loads(row[7])) == ("shared", "Amy", ["1 can tomatoes"])
    assert [(p["code"], p["reason"]) for p in json.loads(row[8])] == [
        ("unresolved_lines", "not_found")
    ]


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
    """A domain calls another domain's service, never its repository. A cook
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


HH = HOUSEHOLD_ID
ALICE = OWNER_ID
BOB = ADMIN_ID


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


def _missing(food_id: str | None, name: str | None = None) -> service.MissingLine:
    return service.MissingLine(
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


def _ids(lines: list[service.MissingLine]) -> list[str | None]:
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


@dataclass(frozen=True)
class _Needs:
    """A recipe's lines and its yield, as a meal's missing foods start from."""

    yield_portions: float
    lines: list[service.NeedLine]


def _needs(
    yield_portions: float, *lines: tuple[str, str | None, float | None, str]
) -> _Needs:
    return _Needs(
        yield_portions,
        [
            service.NeedLine(
                name, food, None if amount is None else Quantity(amount, unit)
            )
            for name, food, amount, unit in lines
        ],
    )


def _week_missing(
    recipe: _Needs,
    stock: list[service.StockRow] | None = None,
    servings: float = 1,
) -> list[service.MissingLine]:
    """One recipe meal of ``servings`` portions on WEEK_DAY, held against ``stock``."""
    meal = service.MealNeed("m", "p", "P", WEEK_DAY, "dinner", servings, None)
    entry = service.NeedEntry(meal, recipe.lines, servings / recipe.yield_portions)
    return service.missing_from_needs([entry], stock or [], {})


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
    lines: list[service.MissingLine], store_id: str | None = None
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
    assert result.added[0].note == service.UNKNOWN_STOCK_NOTE
    assert week.scalar("select note from public.grocery_lines") == (
        service.UNKNOWN_STOCK_NOTE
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


# ---- a quick log's mark where the grocery list and a cook read a food's own row

DELI_BURRITO = "00000000-0000-4000-8000-060000000041"


def _eggs_as_a_burrito(
    real: RealDb,
    *,
    quick_logged: bool,
    weight: float | None,
    usual: bool,
    usual_weight: float | None = None,
) -> None:
    """Eggs read as a burrito: 850 kcal and the other three macros typed on it (one
    serving's while ``quick_logged``) and ``weight`` a piece. With ``usual``, a deli
    burrito with numbers of its own and ``usual_weight`` a piece is its usual product."""
    real.execute(
        "update public.foods set calories = 850, protein_g = 30, carbs_g = 90, "
        "fat_g = 35, nutrition_source = 'manual', quick_logged = %s, "
        "default_unit = 'each', grams_per_each = %s where id = %s",
        (quick_logged, weight, EGGS),
    )
    if usual:
        real.execute(
            "insert into public.foods (id, household_id, kind, name, normalized_name, "
            "default_unit, generic_food_id, calories, protein_g, carbs_g, fat_g, "
            "nutrition_source, grams_per_each) values (%s, %s, 'food', 'Deli burrito', "
            "'deli burrito', 'each', %s, 200, 8, 20, 9, 'manual', %s)",
            (DELI_BURRITO, HH, EGGS, usual_weight),
        )
        real.execute(
            "update public.foods set usual_product_id = %s where id = %s",
            (DELI_BURRITO, EGGS),
        )


# What each food reads its pieces by, at the two places that list every food and read a
# row's own weight: (marked, own weight, a usual with numbers, the usual's weight) and
# whether a piece then converts to its 340 g. A food that is not a quick log keeps
# converting by its own row, whatever its usual weighs; a quick log whose own numbers
# are in use converts nothing; under a usual with numbers it converts as any food does.
_BURRITO_READINGS = pytest.mark.parametrize(
    ("quick_logged", "weight", "usual", "usual_weight", "converts"),
    [
        (True, 340, True, None, True),
        (False, 340, True, None, True),
        (False, 340, True, 100, True),
        (False, None, True, 50, False),
        (True, 340, False, None, False),
    ],
    ids=[
        "a quick log under a usual with numbers",
        "the same food that is not a quick log",
        "a food whose usual weighs another piece",
        "a food with no weight whose usual has one",
        "a quick log whose own numbers are in use",
    ],
)


@_BURRITO_READINGS
async def test_a_grocery_add_nets_the_list_s_pieces_by_the_weight_a_burrito_converts_with(
    week: RealDb,
    quick_logged: bool,
    weight: float | None,
    usual: bool,
    usual_weight: float | None,
    converts: bool,
) -> None:
    _eggs_as_a_burrito(
        week,
        quick_logged=quick_logged,
        weight=weight,
        usual=usual,
        usual_weight=usual_weight,
    )
    await _list_by_hand(EGGS, 2, "each")
    # 6 pieces of 340 g are 2,040 g; the 2 on the list are 680 g where they convert.
    result = await _add_missing(_week_missing(_needs(1, ("Eggs", EGGS, 2040, "g"))))
    assert [(ln.amount, ln.unit) for ln in result.added] == [
        (1360 if converts else 2040, "g")
    ]


_BURRITO_HELD_AS_PIECES = pytest.mark.parametrize(
    ("quick_logged", "usual", "added"),
    [(True, True, []), (False, True, []), (True, False, [680.0])],
    ids=[
        "a quick log under a usual with numbers",
        "the same food that is not a quick log",
        "a quick log whose own numbers are in use",
    ],
)


@_BURRITO_HELD_AS_PIECES
async def test_the_add_missing_tool_counts_the_list_s_pieces_of_a_burrito_by_the_weight_in_use(
    week: RealDb, quick_logged: bool, usual: bool, added: list[float]
) -> None:
    """A meal tomorrow needs 680 g of a burrito that weighs 340 g, and 2 each are on the
    list: the pieces are those 680 g where its usual's numbers are in use or it is no
    quick log, and no amount of grams where its own, one serving's, are."""
    _eggs_as_a_burrito(week, quick_logged=quick_logged, weight=340, usual=usual)
    db = service.Db(OWNER)
    made = await service.create_recipe(
        db, household_id=HH, creator_id=ALICE, name="Burrito bowl", yield_portions=1
    )
    await service.add_ingredient_by_id(db, HH, made.id, EGGS, amount=680, unit="g")
    logged = await call_tool(
        OWNER,
        "log_recipe_for_people",
        {
            "recipe_id": made.id,
            "date": plan_day(1),
            "meal_type": "dinner",
            "member_ids": [ALICE],
            "portions": 1,
        },
    )
    assert not failed(logged), tool_text(logged)
    await _list_by_hand(EGGS, 2, "each")
    result = await call_tool(
        OWNER, "add_missing_to_groceries", {"from": plan_day(1), "to": plan_day(1)}
    )
    assert not failed(result), tool_text(result)
    assert [
        row[0]
        for row in week.rows(
            "select amount::float8 from public.grocery_lines where source = 'plan'"
        )
    ] == added


@_BURRITO_HELD_AS_PIECES
async def test_a_recipe_s_grocery_add_counts_the_fridge_s_pieces_of_a_burrito_by_the_weight_in_use(
    week: RealDb, quick_logged: bool, usual: bool, added: list[float]
) -> None:
    _eggs_as_a_burrito(week, quick_logged=quick_logged, weight=340, usual=usual)
    db = service.Db(OWNER)
    made = await service.create_recipe(
        db, household_id=HH, creator_id=ALICE, name="Burrito bowl", yield_portions=1
    )
    await service.add_ingredient_by_id(db, HH, made.id, EGGS, amount=680, unit="g")
    async with db.tx() as tx:
        listed = await service.foods.list_foods(service.FoodsStore(tx), HH)
    stock = [
        service.kitchen.Item(
            id="i-eggs",
            household_id=HH,
            location_id=FRIDGE,
            kind="food",
            display_name="Eggs",
            amount=2,
            unit="each",
            food_id=EGGS,
        )
    ]
    result = await service.add_recipe_to_grocery(
        OWNER,
        household_id=HH,
        recipe_id=made.id,
        store_id=STORE,
        portion_counts=[1],
        total_portions=None,
        members=[],
        stock=stock,
        catalog=service.foods.effective_foods_from_listed(listed),
    )
    assert [float(ln.amount or 0) for ln in result.added] == added


@_BURRITO_READINGS
async def test_a_cook_totals_the_pieces_and_the_grams_of_a_burrito_by_the_weight_it_converts_with(
    week: RealDb,
    quick_logged: bool,
    weight: float | None,
    usual: bool,
    usual_weight: float | None,
    converts: bool,
) -> None:
    _eggs_as_a_burrito(
        week,
        quick_logged=quick_logged,
        weight=weight,
        usual=usual,
        usual_weight=usual_weight,
    )
    db = service.Db(OWNER)
    made = await service.create_recipe(
        db, household_id=HH, creator_id=ALICE, name="Burrito bowl", yield_portions=1
    )
    await service.add_ingredient_by_id(db, HH, made.id, EGGS, amount=2, unit="each")
    await service.set_recipe_variant(
        db,
        household_id=HH,
        recipe_id=made.id,
        user_id=BOB,
        action="add",
        food_id=EGGS,
        amount=340,
        unit="g",
    )
    done = await service.cook_recipe(
        OWNER, HH, made.id, 1, members=[service.MemberPortion(BOB, 1)]
    )
    assert [(s.unit, s.amount) for s in done.shortfalls] == (
        [("each", 3)] if converts else [("each", 2), ("g", 340)]
    )


BIG_BURRITO = "00000000-0000-4000-8000-0f0000000b12"


def _a_product_of_the_burrito(week: RealDb) -> None:
    week.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "default_unit, generic_food_id, calories, protein_g, carbs_g, fat_g, "
        "nutrition_source, grams_per_each) values (%s, %s, 'food', 'Big burrito', "
        "'big burrito', 'g', %s, 300, 9, 30, 10, 'manual', 120)",
        (BIG_BURRITO, HH, EGGS),
    )


@pytest.mark.parametrize("pieces_first", [True, False])
@pytest.mark.parametrize("weight", [None, 340.0])
async def test_a_burrito_s_pieces_and_its_product_s_grams_stay_two_lines_of_a_cook(
    week: RealDb, weight: float | None, pieces_first: bool
) -> None:
    _eggs_as_a_burrito(
        week, quick_logged=True, weight=weight, usual=False, usual_weight=None
    )
    _a_product_of_the_burrito(week)
    db = service.Db(OWNER)
    made = await service.create_recipe(
        db, household_id=HH, creator_id=ALICE, name="Burrito bowl", yield_portions=1
    )
    lines = [(EGGS, 2, "each"), (BIG_BURRITO, 300, "g")]
    for food_id, amount, unit in lines if pieces_first else reversed(lines):
        await service.add_ingredient_by_id(
            db, HH, made.id, food_id, amount=amount, unit=unit
        )
    done = await service.cook_recipe(OWNER, HH, made.id, 1)
    assert sorted((s.food_id, s.amount, s.unit) for s in done.shortfalls) == sorted(
        [(EGGS, 2, "each"), (BIG_BURRITO, 300, "g")]
    )


@pytest.mark.parametrize(
    ("quick_logged", "usual", "taken"),
    [(True, False, 0), (True, True, 600), (False, False, 600)],
    ids=["its own numbers in use", "under a usual with numbers", "an ordinary food"],
)
async def test_a_product_s_grams_draw_a_burrito_s_pieces_only_by_a_weight_in_use(
    week: RealDb, quick_logged: bool, usual: bool, taken: float
) -> None:
    _eggs_as_a_burrito(
        week, quick_logged=quick_logged, weight=340, usual=usual, usual_weight=None
    )
    _a_product_of_the_burrito(week)
    await kitchen.apply_movement(
        OWNER,
        kitchen.MovementInput(
            household_id=HH, food_id=EGGS, delta=2, unit="each", reason="adjust"
        ),
    )
    db = service.Db(OWNER)
    made = await service.create_recipe(
        db, household_id=HH, creator_id=ALICE, name="Burrito bowl", yield_portions=1
    )
    await service.add_ingredient_by_id(
        db, HH, made.id, BIG_BURRITO, amount=600, unit="g"
    )
    # The preview, the cook and the missing needs give one answer.
    preview = await service.preview_cook_recipe(db, HH, made.id, 1)
    done = await service.cook_recipe(OWNER, HH, made.id, 1)
    short = [] if taken else [(600, "g")]
    assert [(s.amount, s.unit) for s in preview.shortfalls] == short
    assert [(s.amount, s.unit) for s in done.shortfalls] == short
    held = week.rows(
        "select amount::float8 from public.fridge_items where food_id = %s", (EGGS,)
    )
    assert [row[0] for row in held] == ([0.2] if taken else [2])


@pytest.mark.parametrize("weight", [None, 340.0])
def test_a_burrito_s_pieces_on_the_list_cover_no_grams_of_its_product(
    weight: float | None,
) -> None:
    plain = service.foods.Food(
        id=EGGS,
        household_id=HH,
        kind="food",
        name="Burrito",
        normalized_name="burrito",
        calories=850,
        protein_g=30,
        carbs_g=90,
        fat_g=35,
        quick_logged=True,
        grams_per_each=weight,
    )
    product = dataclasses.replace(
        plain,
        id=BIG_BURRITO,
        generic_food_id=EGGS,
        quick_logged=False,
        grams_per_each=120,
    )
    needed = service.Quantity(600, "g")
    line = service.MissingLine(
        BIG_BURRITO, "Big burrito", needed, None, needed, False, False, []
    )
    netted = service.net_of_list(
        [line],
        [
            kitchen.Line(
                "l1",
                HH,
                STORE,
                "",
                "food",
                "Burrito",
                2,
                "each",
                EGGS,
                False,
                "manual",
                None,
                None,
            )
        ],
        service.own_weights_of([plain, product]),
    )
    assert netted == [(line, None)]


@pytest.mark.parametrize(
    ("held", "listed", "expected"),
    [
        ([], [(100, "g")], (Quantity(150, "g"), False, None, Quantity(100, "g"))),
        ([], [(0, "g")], (Quantity(250, "g"), False, None, None)),
        ([], [(2, "each")], (Quantity(250, "g"), False, None, None)),
        (
            [(2, "each")],
            [(100, "g")],
            (Quantity(150, "g"), True, None, Quantity(100, "g")),
        ),
        ([(100, "g")], [(150, "g")], None),
    ],
    ids=[
        "a line in the same unit",
        "a line with no amount",
        "a line that will not convert is no doubt about the stock",
        "the stock cannot be counted, the list still is",
        "the stock and the list together cover it",
    ],
)
def test_the_list_is_taken_off_a_need_beside_the_stock(
    held: list[tuple[float, str]],
    listed: list[tuple[float, str]],
    expected: tuple[Quantity, bool, Quantity | None, Quantity | None] | None,
) -> None:
    meal = service.MealNeed("m", "p", "P", WEEK_DAY, "dinner", 1, None)
    recipe = _needs(1, ("Flour", FLOUR, 250, "g"))
    needs = service.missing_from_needs(
        [service.NeedEntry(meal, recipe.lines, 1)],
        [service.StockRow(Quantity(a, u), FLOUR) for a, u in held],
        {},
    )
    grocery = [
        kitchen.Line(
            f"l{i}",
            HH,
            STORE,
            "",
            "food",
            "Flour",
            a,
            u,
            FLOUR,
            False,
            "manual",
            None,
            None,
        )
        for i, (a, u) in enumerate(listed)
    ]
    lines = [
        line
        for line, covering in service.net_of_list(needs, grocery, {})
        if not covering
    ]
    if expected is None:
        assert lines == []
        return
    (line,) = lines
    missing, unknown, have, _ = expected
    assert (line.missing, line.unknown, line.have) == (missing, unknown, have)


@_BURRITO_HELD_AS_PIECES
async def test_the_missing_read_counts_the_list_s_pieces_of_a_burrito_by_the_weight_in_use(
    week: RealDb, quick_logged: bool, usual: bool, added: list[float]
) -> None:
    """The same as the grocery add reads, now off the missing amount itself: 2
    pieces on the list cover 680 g only where a piece has a weight to convert by."""
    _eggs_as_a_burrito(week, quick_logged=quick_logged, weight=340, usual=usual)
    db = service.Db(OWNER)
    made = await service.create_recipe(
        db, household_id=HH, creator_id=ALICE, name="Burrito bowl", yield_portions=1
    )
    await service.add_ingredient_by_id(db, HH, made.id, EGGS, amount=680, unit="g")
    logged = await call_tool(
        OWNER,
        "log_recipe_for_people",
        {
            "recipe_id": made.id,
            "date": plan_day(1),
            "meal_type": "dinner",
            "member_ids": [ALICE],
            "portions": 1,
        },
    )
    assert not failed(logged), tool_text(logged)
    await _list_by_hand(EGGS, 2, "each")
    lines = (await service.missing_reading(OWNER, HH, plan_day(1), plan_day(1))).lines
    assert [(ln.missing.amount, ln.missing.unit) for ln in lines if ln.missing] == [
        (a, "g") for a in added
    ]


async def _a_meal_needing(
    food_id: str, amount: float, unit: str, *, in_days: int = 1, name: str = "Needs"
) -> str:
    """A recipe meal ``in_days`` days ahead (tomorrow) that needs ``amount`` of the
    food; its day."""
    db = service.Db(OWNER)
    made = await service.create_recipe(
        db, household_id=HH, creator_id=ALICE, name=name, yield_portions=1
    )
    await service.add_ingredient_by_id(
        db, HH, made.id, food_id, amount=amount, unit=unit
    )
    logged = await call_tool(
        OWNER,
        "log_recipe_for_people",
        {
            "recipe_id": made.id,
            "date": plan_day(in_days),
            "meal_type": "dinner",
            "member_ids": [ALICE],
            "portions": 1,
        },
    )
    assert not failed(logged), tool_text(logged)
    return plan_day(in_days)


def _flour_on_list(real: RealDb) -> list[float]:
    return [
        row[0]
        for row in real.rows(
            "select amount::float8 from public.grocery_lines "
            "where food_id = %s and not checked order by created_at",
            (FLOUR,),
        )
    ]


async def test_two_adds_at_once_of_a_partly_listed_food_end_with_exactly_the_need(
    week: RealDb,
) -> None:
    """Both read 300 g missing beside 200 g listed; under the lock the second sees the
    first's line, so the list ends at 500 g, not 800."""
    day = await _a_meal_needing(FLOUR, 500, "g")
    await _list_by_hand(FLOUR, 200, "g")
    reading = await service.missing_reading(OWNER, HH, day, day)
    assert [ln.missing for ln in reading.lines] == [Quantity(300, "g")]
    first, second = await asyncio.gather(
        _add_missing(reading.needs), _add_missing(reading.needs)
    )
    assert sorted(len(r.added) for r in (first, second)) == [0, 1]
    assert sorted(len(r.on_list) for r in (first, second)) == [0, 1]
    assert sorted(_flour_on_list(week)) == [200, 300]


@pytest.mark.parametrize(
    ("change", "added", "on_list", "listed_after"),
    [
        ("add", [], 1, [200, 300]),
        ("raise", [150], 0, [350, 150]),
        ("check", [500], 0, [500]),
        ("delete", [500], 0, [500]),
    ],
    ids=[
        "a line was added",
        "the line was raised",
        "the line was checked off",
        "the line was deleted",
    ],
)
async def test_an_add_counts_the_list_as_it_is_under_the_lock_not_as_it_was_read(
    week: RealDb,
    change: str,
    added: list[float],
    on_list: int,
    listed_after: list[float],
) -> None:
    day = await _a_meal_needing(FLOUR, 500, "g")
    line_id = await _list_by_hand(FLOUR, 200, "g")
    reading = await service.missing_reading(OWNER, HH, day, day)
    assert [ln.missing for ln in reading.lines] == [Quantity(300, "g")]
    if change == "add":
        await _list_by_hand(FLOUR, 300, "g")
    elif change == "raise":
        week.execute(
            "update public.grocery_lines set amount = 350 where id = %s", (line_id,)
        )
    elif change == "check":
        week.execute(
            "update public.grocery_lines set checked = true where id = %s", (line_id,)
        )
    else:
        week.execute("delete from public.grocery_lines where id = %s", (line_id,))
    result = await _add_missing(reading.needs)
    assert [ln.amount for ln in result.added] == added
    assert len(result.on_list) == on_list
    assert _flour_on_list(week) == listed_after


@_BURRITO_READINGS
async def test_the_missing_read_and_the_add_count_the_list_alike_whichever_weight_a_food_has(
    week: RealDb,
    quick_logged: bool,
    weight: float | None,
    usual: bool,
    usual_weight: float | None,
    converts: bool,
) -> None:
    """A food whose own columns and its usual product's disagree: the read and the add
    take the same grams off, by the food's own weight."""
    _eggs_as_a_burrito(
        week,
        quick_logged=quick_logged,
        weight=weight,
        usual=usual,
        usual_weight=usual_weight,
    )
    day = await _a_meal_needing(EGGS, 2040, "g")
    await _list_by_hand(EGGS, 2, "each")
    reading = await service.missing_reading(OWNER, HH, day, day)
    shown = 1360 if converts else 2040
    assert [ln.missing for ln in reading.lines] == [Quantity(shown, "g")]
    result = await _add_missing(reading.needs)
    assert [(ln.amount, ln.unit) for ln in result.added] == [(shown, "g")]


async def test_the_notice_of_a_partly_listed_food_names_what_is_still_needed(
    week: RealDb,
) -> None:
    """500 g needed, 200 g listed: the notice says 300 g, as the list's own cover
    did before the read counted the list."""
    day = await _a_meal_needing(FLOUR, 500, "g")
    await _list_by_hand(FLOUR, 200, "g")
    needs = (await service.missing_reading(OWNER, HH, day, day)).needs
    async with service.Db(OWNER).tx() as tx:
        listed = await service.foods.list_foods(service.FoodsStore(tx), HH)
        grocery = await kitchen.list_lines(tx, HH)
    found = service.plan_missing_notices(
        missing=needs,
        lines=grocery,
        foods_by_id=service.own_weights_of(listed),
        today=plan_day(0),
    )
    assert [n.params["amounts"] for n in found] == ["300 g"]


async def test_the_add_missing_tool_says_why_a_past_range_adds_nothing(
    week: RealDb,
) -> None:
    """The agent's answer says past days are not counted as missing; a range that
    reaches today with nothing to buy does not say it."""
    for preview in (True, False):
        past = await call_tool(
            OWNER,
            "add_missing_to_groceries",
            {"from": plan_day(-4), "to": plan_day(-2), "preview": preview},
        )
        assert not failed(past), tool_text(past)
        assert "Past days are not counted as missing." in tool_text(past)
        ahead = await call_tool(
            OWNER,
            "add_missing_to_groceries",
            {"from": plan_day(0), "to": plan_day(2), "preview": preview},
        )
        assert not failed(ahead), tool_text(ahead)
        assert "Past days" not in tool_text(ahead)
    assert _listed(week) == []


async def test_the_add_missing_tool_names_the_foods_already_on_the_list(
    kitchen: RealDb,
) -> None:
    """A second add writes nothing and says which foods the list holds already; a
    preview says nothing is missing."""
    rid = (await omelette(kitchen))["id"]
    assert (await log_recipe(kitchen, rid, date=plan_day(1))).status_code == 201
    args = {"from": plan_day(1), "to": plan_day(1), "preview": False}
    first = await call_tool(OWNER, "add_missing_to_groceries", args)
    assert "Added 2 to the grocery list" in tool_text(first)
    rows = "select id, amount from public.grocery_lines order by id"
    before = kitchen.rows(rows)
    again = tool_text(await call_tool(OWNER, "add_missing_to_groceries", args))
    assert "Added 0 to the grocery list." in again
    held = again.split("Already on the list: ")[1]
    assert "Eggs" in held
    assert "Milk" in held
    assert kitchen.rows(rows) == before
    preview = await call_tool(
        OWNER, "add_missing_to_groceries", args | {"preview": True}
    )
    assert "Nothing is missing" in tool_text(preview)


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


async def test_an_import_line_by_barcode_is_refused_while_the_copy_loads(
    mentions: RealDb,
) -> None:
    mentions.execute("update public.off_sync_state set ready = false where id = 1")
    with pytest.raises(service.RecipeInputError) as refused:
        await _imported(
            "Pour the cola.",
            service.ImportLine("cola", 330, "ml", barcode="5449000000996"),
        )
    assert str(refused.value) == food_source.STILL_LOADING
    assert mentions.scalar("select count(*) from public.recipes") == 0


async def test_an_import_line_by_barcode_that_completes_a_product_chooses_its_plain_food_again(
    mentions: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A product of the household's own that Open Food Facts gives its last macro is
    now a candidate for the plain food it is filed under: the import that scanned it
    chooses that food's fallback again once it has committed, and tells the recipes
    of the product and of the plain food."""
    told: list[set[str]] = []

    async def follow(_actor: object, _household: str, ids: Any) -> None:
        told.append(set(ids))

    monkeypatch.setattr(recipe_follow, "_follow", follow)
    plain, product, code = (
        "00000000-0000-4000-8000-0a0000000001",
        "00000000-0000-4000-8000-0a0000000002",
        "4006381333931",
    )
    mentions.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name) "
        "values (%s, %s, 'food', 'Quail eggs', 'quail eggs')",
        (plain, HOUSEHOLD_ID),
    )
    mentions.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "generic_food_id, calories, protein_g, carbs_g, nutrition_source, "
        "off_source_id, nutrition_basis) "
        "values (%s, %s, 'food', 'Scanned eggs', 'scanned eggs', %s, 400, 20, 2, "
        "'openfoodfacts', %s, '100g')",
        (product, HOUSEHOLD_ID, plain, code),
    )
    mentions.execute(
        "insert into public.food_barcodes (household_id, barcode, food_id) "
        "values (%s, %s, %s)",
        (HOUSEHOLD_ID, code, product),
    )
    document = {
        "product_name": "Scanned eggs",
        "nutriments": {
            "energy-kcal_100g": 410,
            "proteins_100g": 25,
            "carbohydrates_100g": 1.3,
            "fat_100g": 33,
        },
    }
    mentions.execute(
        "insert into public.off_products (code, product, last_modified_t) "
        "values (%s, %s::jsonb, 1)",
        (code, json.dumps(document)),
    )
    mentions.execute(
        "insert into public.off_sync_state (id, region, ready, row_count) "
        "values (1, 'us', true, 1) on conflict (id) do update set ready = true"
    )
    pick = "select fallback_product_id::text from public.foods where id = %s"
    assert mentions.scalar(pick, (plain,)) is None
    await _imported("Pour the cola.", service.ImportLine("eggs", 2, None, barcode=code))
    assert (
        mentions.scalar("select fat_g from public.foods where id = %s", (product,))
        is not None
    )
    assert mentions.scalar(pick, (plain,)) == product
    assert told == [{plain, product}]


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
    """A pint, a quart and a gallon each stay the unit the line was written in."""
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
        assert kitchen_service.ledger_matches_stock(
            items, movements, food, per_serving=False
        ), food.name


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


# ---- a shared recipe writes a food held by a fallback with the fallback's numbers


def _shared(*foods: Food, catalog: dict[str, Food] | None = None) -> dict[str, Any]:
    held = catalog or {f.id: f for f in foods}
    resolved = {f.id: foods_service.effective_food(f, held) for f in foods}
    doc = service.recipe_share_document(
        _share_recipe(), [_share_line()], {f.id: f for f in foods}, effective=resolved
    )
    assert doc is not None
    return doc["ingredients"][0]["food"]


def test_a_food_held_by_a_fallback_product_is_shared_with_its_numbers() -> None:
    plain = _share_food(
        calories=None, protein_g=None, carbs_g=None, fiber_g=None, sugar_g=None,
        saturated_fat_g=None, grams_per_ml=None, nutrition_source=None,
    )  # fmt: skip
    product = _share_food(
        id="55555555-5555-4555-8555-555555555555",
        generic_food_id=SHARE_FOOD,
        grams_per_each=61,
        grams_per_ml=None,
        fat_g=1.1,
    )
    plain = dataclasses.replace(plain, fallback_product_id=product.id)
    block = _shared(plain, catalog={plain.id: plain, product.id: product})
    assert (block["calories"], block["protein_g"], block["fat_g"]) == (352, 24.6, 1.1)
    assert block["grams_per_each"] == 61
    assert "brand" not in json.dumps(block)


def test_a_food_held_by_an_open_food_facts_fallback_is_shared_per_100_ml() -> None:
    plain = _share_food(
        calories=None, protein_g=None, carbs_g=None, fiber_g=None, sugar_g=None,
        saturated_fat_g=None, grams_per_ml=None, nutrition_source=None,
        fallback_off_code="0123456789029",
        fallback_off=food_source.off_fallback_row(
            {
                "product_name": "Half & Half",
                "nutrition_data_per": "100ml",
                "nutriments": {
                    "energy-kcal_100g": 133.33, "proteins_100g": 3.33,
                    "carbohydrates_100g": 3.33, "fat_100g": 10,
                },
            },
            "0123456789029",
        ),
    )  # fmt: skip
    block = _shared(plain)
    assert (block["calories"], block["fat_g"], block["nutrition_basis"]) == (
        133.3,
        10,
        "100ml",
    )
    assert "Half" not in json.dumps(block)
    assert "0123456789029" not in json.dumps(block)


def test_a_food_read_through_its_usual_product_is_shared_with_the_product_s_numbers() -> (
    None
):
    plain = _share_food(calories=352)
    usual = _share_food(
        id="66666666-6666-4666-8666-666666666666",
        generic_food_id=SHARE_FOOD,
        calories=999,
        grams_per_each=77,
    )
    plain = dataclasses.replace(plain, usual_product_id=usual.id)
    block = _shared(plain, catalog={plain.id: plain, usual.id: usual})
    assert (block["calories"], block["grams_per_each"]) == (999, 77)
    assert block["own_numbers"] is False


_NO_NUMBERS = dict(
    calories=None, protein_g=None, carbs_g=None, fiber_g=None, sugar_g=None,
    saturated_fat_g=None, nutrition_source=None,
)  # fmt: skip
PRODUCT_ID = "55555555-5555-4555-8555-555555555555"
USUAL_ID = "66666666-6666-4666-8666-666666666666"


def _fallback_product(**over: Any) -> Food:
    """A product with all four macros, filed under the shared food."""
    return _share_food(id=PRODUCT_ID, generic_food_id=SHARE_FOOD, fat_g=1.1, **over)


def test_a_food_held_by_a_fallback_is_shared_with_the_fallback_s_factors_first() -> (
    None
):
    # The food weighs an item 10 g and a millilitre 0.85 g itself; its numbers come
    # from the fallback product, which weighs 61 g and 1.2 g. Logging, totals and
    # cooking read the fallback's, so the shared recipe does too.
    plain = _share_food(grams_per_each=10, **_NO_NUMBERS)
    plain = dataclasses.replace(plain, fallback_product_id=PRODUCT_ID)
    product = _fallback_product(grams_per_each=61, grams_per_ml=1.2)
    catalog = {plain.id: plain, product.id: product}
    block = _shared(plain, catalog=catalog)
    assert (block["grams_per_each"], block["grams_per_ml"]) == (61, 1.2)
    eff = foods_service.effective_food(plain, catalog)
    assert eff.source == "fallback"
    assert (block["grams_per_each"], block["grams_per_ml"]) == (
        eff.food.grams_per_each,
        eff.food.grams_per_ml,
    )


def test_a_food_held_by_a_fallback_is_shared_with_the_usual_product_s_factors_next() -> (
    None
):
    # A fallback with no weight leaves the item to the usual product (it has no
    # nutrients, so the numbers are the fallback's), and the millilitre to the food.
    plain = _share_food(grams_per_each=10, **_NO_NUMBERS)
    plain = dataclasses.replace(
        plain, usual_product_id=USUAL_ID, fallback_product_id=PRODUCT_ID
    )
    usual = _share_food(
        id=USUAL_ID,
        generic_food_id=SHARE_FOOD,
        grams_per_each=30,
        grams_per_ml=None,
        **_NO_NUMBERS,
    )
    product = _fallback_product(grams_per_each=None, grams_per_ml=None)
    block = _shared(
        plain, catalog={plain.id: plain, usual.id: usual, product.id: product}
    )
    assert (block["grams_per_each"], block["grams_per_ml"]) == (30, 0.85)
    assert block["calories"] == 352


def test_a_food_with_custom_numbers_is_shared_with_its_own_factors_beside_a_fallback() -> (
    None
):
    # All four macros typed on the food: custom numbers, so the fallback is not read.
    plain = _share_food(grams_per_each=10, fat_g=1.0)
    plain = dataclasses.replace(plain, fallback_product_id=PRODUCT_ID)
    product = _fallback_product(grams_per_each=61, grams_per_ml=1.2)
    catalog = {plain.id: plain, product.id: product}
    assert foods_service.effective_food(plain, catalog).source == "custom"
    block = _shared(plain, catalog=catalog)
    assert (block["grams_per_each"], block["grams_per_ml"]) == (10, 0.85)


# ============================================================================
# A recipe line while ``strict-macros`` is on: a measured line (added, changed, swapped
# or put in a person's version) names a food that must have calories, protein, carbs and
# fat, or the write is refused naming them; ``macros`` sent with it are saved first, in
# the same transaction, and the recipes and planned meals that read the food follow.
# A to-taste line is never checked, and a refusal leaves every table as it was.
# ============================================================================

FOUR = ["calories", "protein_g", "carbs_g", "fat_g"]
FLOUR_MACROS = {
    "basis": "per_100g",
    "calories": "364",
    "protein_g": "10",
    "carbs_g": "76",
    "fat_g": "1",
}


async def signed_in(person: str = OWNER_ID) -> str:
    """A session made before a test reads the tables, so it is not a change."""
    return await create_session(person, None, None)


async def call(
    real: RealDb, method: str, path: str, body: Any = None, token: str | None = None
) -> Any:
    token = token or await signed_in()
    async with served(auth_app(real), real) as client:
        client.cookies.set("nm_session", token)
        return await client.request(method, path, json=body)


def api(path: str) -> str:
    return f"/api/v1/recipes{path}"


def numbers(real: RealDb, food_id: str) -> tuple[Any, ...]:
    return real.rows(
        "select calories::float8, protein_g::float8, carbs_g::float8, fat_g::float8, "
        "nutrition_source from public.foods where id = %s",
        (food_id,),
    )[0]


def lines(real: RealDb, recipe_id: str) -> list[tuple[Any, ...]]:
    return real.rows(
        "select display_name, amount::float8, unit from public.recipe_ingredients "
        "where recipe_id = %s order by sort_order",
        (recipe_id,),
    )


# ---- adding a line


async def test_a_measured_line_for_a_new_food_is_refused_and_nothing_is_made(
    kitchen: RealDb,
) -> None:
    recipe = await omelette(kitchen)
    set_strict_macros(kitchen, True)
    token = await signed_in()
    before = table_state(kitchen)
    res = await call(
        kitchen,
        "POST",
        api(f"/recipes/{recipe['id']}/ingredients"),
        {"name": "Lentils", "amount": 200, "unit": "g"},
        token,
    )
    assert res.status_code == 400, res.text
    body = res.json()
    assert body["code"] == "needs_macros"
    assert body["food_id"] is None
    assert body["name"] == "Lentils"
    assert body["missing"] == FOUR
    assert table_state(kitchen) == before


async def test_a_to_taste_line_for_a_new_food_is_added_while_the_flag_is_on(
    kitchen: RealDb,
) -> None:
    recipe = await omelette(kitchen)
    set_strict_macros(kitchen, True)
    res = await call(
        kitchen,
        "POST",
        api(f"/recipes/{recipe['id']}/ingredients"),
        {"name": "Salt flakes"},
    )
    assert res.status_code == 201, res.text
    assert res.json()["quantity"] is None


@pytest.mark.parametrize("strict", [True, False])
async def test_a_measured_line_for_a_short_food_is_refused_only_while_the_flag_is_on(
    kitchen: RealDb, strict: bool
) -> None:
    recipe = await omelette(kitchen)
    set_strict_macros(kitchen, strict)
    token = await signed_in()
    before = table_state(kitchen)
    res = await call(
        kitchen,
        "POST",
        api(f"/recipes/{recipe['id']}/ingredients"),
        {"food_id": FLOUR, "amount": 100, "unit": "g"},
        token,
    )
    if strict:
        assert res.status_code == 400, res.text
        assert res.json()["food_id"] == FLOUR
        assert table_state(kitchen) == before
    else:
        assert res.status_code == 201, res.text


@pytest.mark.parametrize("strict", [True, False])
async def test_a_line_added_to_a_draft_is_checked_as_on_a_saved_recipe(
    kitchen: RealDb, strict: bool
) -> None:
    recipe = await omelette(kitchen)
    kitchen.execute(
        "update public.recipes set verification = 'unverified' where id = %s",
        (recipe["id"],),
    )
    set_strict_macros(kitchen, strict)
    token = await signed_in()
    before = table_state(kitchen)
    res = await call(
        kitchen,
        "POST",
        api(f"/recipes/{recipe['id']}/ingredients"),
        {"food_id": FLOUR, "amount": 100, "unit": "g"},
        token,
    )
    if strict:
        assert res.status_code == 400, res.text
        assert res.json()["code"] == "needs_macros"
        assert res.json()["food_id"] == FLOUR
        assert table_state(kitchen) == before
    else:
        assert res.status_code == 201, res.text


@pytest.mark.parametrize("strict", [True, False])
async def test_a_line_naming_an_archived_food_is_unknown_with_the_flag_on_or_off(
    kitchen: RealDb, strict: bool
) -> None:
    recipe = await omelette(kitchen)
    kitchen.execute(
        "update public.foods set archived_at = now() where id = %s", (FLOUR,)
    )
    set_strict_macros(kitchen, strict)
    token = await signed_in()
    before = table_state(kitchen)
    res = await call(
        kitchen,
        "POST",
        api(f"/recipes/{recipe['id']}/ingredients"),
        {"food_id": FLOUR, "amount": 100, "unit": "g"},
        token,
    )
    assert res.status_code == 422, res.text
    assert res.json()["detail"] == "Unknown food."
    assert table_state(kitchen) == before


async def test_a_line_by_name_that_asks_about_similar_foods_writes_nothing(
    kitchen: RealDb,
) -> None:
    """The recipe is locked when the name turns out to be like a food of the
    catalog: the answer is the question, and nothing is written."""
    recipe = await omelette(kitchen)
    kitchen.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "calories, protein_g, carbs_g, fat_g, nutrition_source) values "
        "(%s, %s, 'food', 'Red onion', 'red onion', 40, 1, 9, 0.1, 'manual')",
        ("00000000-0000-4000-8000-0c0000000001", HOUSEHOLD_ID),
    )
    set_strict_macros(kitchen, True)
    token = await signed_in()
    before = table_state(kitchen)
    res = await call(
        kitchen,
        "POST",
        api(f"/recipes/{recipe['id']}/ingredients"),
        {"name": "Onion", "amount": 1, "unit": "g"},
        token,
    )
    assert res.status_code == 409, res.text
    assert res.json()["similar"][0]["name"] == "Onion"
    assert table_state(kitchen) == before


@pytest.mark.parametrize("strict", [True, False])
async def test_macros_are_saved_with_a_line_and_the_line_is_added(
    kitchen: RealDb, strict: bool
) -> None:
    recipe = await omelette(kitchen)
    set_strict_macros(kitchen, strict)
    res = await call(
        kitchen,
        "POST",
        api(f"/recipes/{recipe['id']}/ingredients"),
        {"food_id": FLOUR, "amount": 100, "unit": "g", "macros": FLOUR_MACROS},
    )
    assert res.status_code == 201, res.text
    assert numbers(kitchen, FLOUR) == (364, 10, 76, 1, "manual")
    assert ("Flour", 100, "g") in lines(kitchen, recipe["id"])


async def test_macros_with_a_new_food_by_name_make_it_with_them(
    kitchen: RealDb,
) -> None:
    recipe = await omelette(kitchen)
    set_strict_macros(kitchen, True)
    res = await call(
        kitchen,
        "POST",
        api(f"/recipes/{recipe['id']}/ingredients"),
        {"name": "Lentils", "amount": 200, "unit": "g", "macros": FLOUR_MACROS},
    )
    assert res.status_code == 201, res.text
    made = kitchen.rows(
        "select calories::float8, nutrition_source from public.foods "
        "where name = 'Lentils'"
    )
    assert made == [(364, "manual")]


async def test_a_line_that_fails_its_check_after_the_macros_keeps_none_of_them(
    kitchen: RealDb,
) -> None:
    """A saved recipe may not fail its check: an edit that would is refused whole,
    macros included."""
    recipe = await omelette(kitchen)
    kitchen.execute(
        "update public.recipes set verification = 'verified' where id = %s",
        (recipe["id"],),
    )
    set_strict_macros(kitchen, True)
    token = await signed_in()
    before = table_state(kitchen)
    res = await call(
        kitchen,
        "POST",
        api(f"/recipes/{recipe['id']}/ingredients"),
        {
            "food_id": FLOUR,
            "amount": 100,
            "unit": "g",
            "macros": {**FLOUR_MACROS, "protein_g": "-3"},
        },
        token,
    )
    assert res.status_code == 422, res.text
    assert res.json()["field"] == "protein_g"
    assert table_state(kitchen) == before


async def test_a_line_whose_write_fails_after_the_macros_keeps_none_of_them(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    from foodable_api.domains.recipes import service

    recipe = await omelette(kitchen)

    async def refuse(*_: Any, **__: Any) -> None:
        raise service.RecipeInputError("A saved recipe cannot lose its check.")

    monkeypatch.setattr(service, "guard_base_edit", refuse)
    set_strict_macros(kitchen, True)
    token = await signed_in()
    before = table_state(kitchen)
    res = await call(
        kitchen,
        "POST",
        api(f"/recipes/{recipe['id']}/ingredients"),
        {"food_id": FLOUR, "amount": 100, "unit": "g", "macros": FLOUR_MACROS},
        token,
    )
    assert res.status_code == 422, res.text
    assert table_state(kitchen) == before
    assert numbers(kitchen, FLOUR) == (None, None, None, None, None)


# ---- changing a line


async def _line_of(real: RealDb, recipe_id: str, food_id: str) -> str:
    return str(
        real.scalar(
            "select id::text from public.recipe_ingredients "
            "where recipe_id = %s and food_id = %s",
            (recipe_id, food_id),
        )
    )


async def test_a_new_amount_for_a_line_with_a_short_food_is_refused_while_the_flag_is_on(
    kitchen: RealDb,
) -> None:
    recipe = await omelette(kitchen)
    line = await _line_of(kitchen, recipe["id"], EGGS)
    set_strict_macros(kitchen, True)
    token = await signed_in()
    before = table_state(kitchen)
    res = await call(
        kitchen,
        "PATCH",
        api(f"/recipes/{recipe['id']}/ingredients/{line}"),
        {"amount": 6},
        token,
    )
    assert res.status_code == 400, res.text
    assert res.json()["food_id"] == EGGS
    assert table_state(kitchen) == before
    set_strict_macros(kitchen, False)
    res = await call(
        kitchen,
        "PATCH",
        api(f"/recipes/{recipe['id']}/ingredients/{line}"),
        {"amount": 6},
        token,
    )
    assert res.status_code == 200, res.text


async def test_a_line_made_to_taste_needs_no_numbers(kitchen: RealDb) -> None:
    recipe = await omelette(kitchen)
    line = await _line_of(kitchen, recipe["id"], EGGS)
    set_strict_macros(kitchen, True)
    res = await call(
        kitchen,
        "PATCH",
        api(f"/recipes/{recipe['id']}/ingredients/{line}"),
        {"amount": None},
    )
    assert res.status_code == 200, res.text
    assert res.json()["quantity"] is None


async def test_macros_sent_with_an_edit_are_saved_on_the_lines_food(
    kitchen: RealDb,
) -> None:
    recipe = await omelette(kitchen)
    line = await _line_of(kitchen, recipe["id"], EGGS)
    set_strict_macros(kitchen, True)
    res = await call(
        kitchen,
        "PATCH",
        api(f"/recipes/{recipe['id']}/ingredients/{line}"),
        {"amount": 6, "macros": {**FLOUR_MACROS, "calories": "143"}},
    )
    assert res.status_code == 200, res.text
    assert numbers(kitchen, EGGS) == (143, 10, 76, 1, "manual")


async def test_swapping_a_line_to_a_short_food_is_refused_and_keeps_the_line(
    kitchen: RealDb,
) -> None:
    recipe = await omelette(kitchen)
    line = await _line_of(kitchen, recipe["id"], MILK)
    set_strict_macros(kitchen, True)
    token = await signed_in()
    before = table_state(kitchen)
    res = await call(
        kitchen,
        "PATCH",
        api(f"/recipes/{recipe['id']}/ingredients/{line}"),
        {"food_id": FLOUR},
        token,
    )
    assert res.status_code == 400, res.text
    assert res.json()["food_id"] == FLOUR
    assert table_state(kitchen) == before


async def test_swapping_a_line_by_name_to_a_new_food_with_macros_makes_it(
    kitchen: RealDb,
) -> None:
    recipe = await omelette(kitchen)
    line = await _line_of(kitchen, recipe["id"], MILK)
    set_strict_macros(kitchen, True)
    refused = await call(
        kitchen,
        "PATCH",
        api(f"/recipes/{recipe['id']}/ingredients/{line}"),
        {"food_name": "Oat drink"},
    )
    assert refused.status_code == 400, refused.text
    assert refused.json()["food_id"] is None
    res = await call(
        kitchen,
        "PATCH",
        api(f"/recipes/{recipe['id']}/ingredients/{line}"),
        {"food_name": "Oat drink", "macros": FLOUR_MACROS},
    )
    assert res.status_code == 200, res.text
    assert res.json()["display_name"] == "Oat drink"


# ---- a person's version


async def test_a_food_added_to_a_version_is_checked_when_measured_only(
    kitchen: RealDb,
) -> None:
    recipe = await omelette(kitchen)
    set_strict_macros(kitchen, True)
    token = await signed_in()
    before = table_state(kitchen)
    res = await call(
        kitchen,
        "POST",
        api(f"/recipes/{recipe['id']}/variants/me/changes"),
        {"action": "add", "food_id": FLOUR, "amount": 30, "unit": "g"},
        token,
    )
    assert res.status_code == 400, res.text
    assert res.json()["food_id"] == FLOUR
    assert table_state(kitchen) == before
    to_taste = await call(
        kitchen,
        "POST",
        api(f"/recipes/{recipe['id']}/variants/me/changes"),
        {"action": "add", "food_id": FLOUR},
    )
    assert to_taste.status_code == 201, to_taste.text
    saved = await call(
        kitchen,
        "POST",
        api(f"/recipes/{recipe['id']}/variants/me/changes"),
        {
            "action": "add",
            "food_id": FLOUR,
            "amount": 30,
            "unit": "g",
            "macros": FLOUR_MACROS,
        },
    )
    assert saved.status_code == 201, saved.text
    assert numbers(kitchen, FLOUR) == (364, 10, 76, 1, "manual")


async def change_version(
    real: RealDb, recipe_id: str, body: dict[str, Any], token: str | None = None
) -> Any:
    path = api(f"/recipes/{recipe_id}/variants/me/changes")
    return await call(real, "POST", path, body, token)


async def test_an_amount_in_a_version_is_checked_as_the_base_line_s_is(
    kitchen: RealDb,
) -> None:
    recipe = await omelette(kitchen)
    line = await _line_of(kitchen, recipe["id"], EGGS)
    six = {"action": "amount", "ingredient_id": line, "amount": 6, "unit": "each"}
    token = await signed_in()
    set_strict_macros(kitchen, True)
    before = table_state(kitchen)
    refused = await change_version(kitchen, recipe["id"], six, token)
    assert refused.status_code == 400, refused.text
    assert refused.json()["code"] == "needs_macros"
    assert refused.json()["food_id"] == EGGS
    assert table_state(kitchen) == before
    to_taste = await change_version(
        kitchen, recipe["id"], {"action": "amount", "ingredient_id": line}, token
    )
    assert to_taste.status_code == 201, to_taste.text
    saved = await change_version(
        kitchen, recipe["id"], {**six, "macros": FLOUR_MACROS}, token
    )
    assert saved.status_code == 201, saved.text
    assert numbers(kitchen, EGGS) == (364, 10, 76, 1, "manual")


async def test_an_amount_that_measures_a_to_taste_line_in_a_version_is_checked(
    kitchen: RealDb,
) -> None:
    recipe = await omelette(kitchen)
    added = await call(
        kitchen, "POST", api(f"/recipes/{recipe['id']}/ingredients"), {"food_id": FLOUR}
    )
    assert added.status_code == 201, added.text
    line = await _line_of(kitchen, recipe["id"], FLOUR)
    body = {"action": "amount", "ingredient_id": line, "amount": 30, "unit": "g"}
    token = await signed_in()
    set_strict_macros(kitchen, True)
    before = table_state(kitchen)
    refused = await change_version(kitchen, recipe["id"], body, token)
    assert refused.status_code == 400, refused.text
    assert refused.json()["food_id"] == FLOUR
    assert table_state(kitchen) == before
    set_strict_macros(kitchen, False)
    unchecked = await change_version(kitchen, recipe["id"], body, token)
    assert unchecked.status_code == 201, unchecked.text


async def test_an_amount_is_checked_on_the_food_the_person_swapped_in(
    kitchen: RealDb,
) -> None:
    recipe = await omelette(kitchen)
    line = await _line_of(kitchen, recipe["id"], EGGS)
    token = await signed_in()
    swapped = await change_version(
        kitchen,
        recipe["id"],
        {
            "action": "food",
            "ingredient_id": line,
            "food_id": FLOUR,
            "amount": 30,
            "unit": "g",
        },
        token,
    )
    assert swapped.status_code == 201, swapped.text
    body = {"action": "amount", "ingredient_id": line, "amount": 60, "unit": "g"}
    set_strict_macros(kitchen, True)
    refused = await change_version(kitchen, recipe["id"], body, token)
    assert refused.status_code == 400, refused.text
    assert refused.json()["food_id"] == FLOUR
    saved = await change_version(
        kitchen, recipe["id"], {**body, "macros": FLOUR_MACROS}, token
    )
    assert saved.status_code == 201, saved.text
    assert numbers(kitchen, FLOUR) == (364, 10, 76, 1, "manual")
    assert numbers(kitchen, EGGS)[0] is None  # the base line's food is not read


async def to_taste_line(real: RealDb, recipe_id: str, food_id: str) -> str:
    path = api(f"/recipes/{recipe_id}/ingredients")
    added = await call(real, "POST", path, {"food_id": food_id})
    assert added.status_code == 201, added.text
    return await _line_of(real, recipe_id, food_id)


async def test_a_swap_that_keeps_the_base_amount_is_checked(kitchen: RealDb) -> None:
    recipe = await omelette(kitchen)
    line = await _line_of(kitchen, recipe["id"], EGGS)
    set_strict_macros(kitchen, True)
    swap = {"action": "food", "ingredient_id": line, "food_id": FLOUR}
    before = table_state(kitchen)
    refused = await change_version(kitchen, recipe["id"], swap)
    assert refused.status_code == 400, refused.text
    assert refused.json()["food_id"] == FLOUR
    assert table_state(kitchen) == before
    saved = await change_version(
        kitchen, recipe["id"], {**swap, "macros": FLOUR_MACROS}
    )
    assert saved.status_code == 201, saved.text
    assert numbers(kitchen, FLOUR) == (364, 10, 76, 1, "manual")


async def test_a_swap_that_keeps_the_amount_a_person_set_is_checked(
    kitchen: RealDb,
) -> None:
    recipe = await omelette(kitchen)
    line = await to_taste_line(kitchen, recipe["id"], FLOUR)
    token = await signed_in()
    amount = {"action": "amount", "ingredient_id": line, "amount": 30, "unit": "g"}
    set_amount = await change_version(kitchen, recipe["id"], amount, token)
    assert set_amount.status_code == 201, set_amount.text
    set_strict_macros(kitchen, True)
    before = table_state(kitchen)
    swap = {"action": "food", "ingredient_id": line, "food_id": EGGS}
    refused = await change_version(kitchen, recipe["id"], swap, token)
    assert refused.status_code == 400, refused.text
    assert refused.json()["food_id"] == EGGS
    assert table_state(kitchen) == before


async def test_a_swap_on_a_line_a_person_left_to_taste_is_not_checked(
    kitchen: RealDb,
) -> None:
    recipe = await omelette(kitchen)
    line = await _line_of(kitchen, recipe["id"], EGGS)
    token = await signed_in()
    to_taste = {"action": "amount", "ingredient_id": line}
    first = await change_version(kitchen, recipe["id"], to_taste, token)
    assert first.status_code == 201, first.text
    set_strict_macros(kitchen, True)
    swap = {"action": "food", "ingredient_id": line, "food_id": FLOUR}
    swapped = await change_version(kitchen, recipe["id"], swap, token)
    assert swapped.status_code == 201, swapped.text
    assert swapped.json()["amount"] is None


def swap_behind_the_check(
    real: RealDb, recipe_id: str, line: str, user_id: str, food_id: str
) -> None:
    """A person's swap of a line, committed on a connection of its own."""
    real.execute(
        "insert into public.recipe_variant_overrides (household_id, recipe_id, "
        "user_id, ingredient_id, action, food_id, display_name) "
        "values (%s, %s, %s, %s, 'food', %s, 'Swapped')",
        (HOUSEHOLD_ID, recipe_id, user_id, line, food_id),
    )


async def test_an_amount_is_not_checked_on_the_food_someone_else_swapped_in(
    kitchen: RealDb,
) -> None:
    recipe = await omelette(kitchen)
    line = await to_taste_line(kitchen, recipe["id"], FLOUR)
    kitchen.execute(
        "update public.foods set calories = 364, protein_g = 10, carbs_g = 76, "
        "fat_g = 1, nutrition_source = 'manual' where id = %s",
        (FLOUR,),
    )
    swap_behind_the_check(kitchen, recipe["id"], line, MEMBER_ID, EGGS)
    set_strict_macros(kitchen, True)
    body = {"action": "amount", "ingredient_id": line, "amount": 30, "unit": "g"}
    saved = await change_version(kitchen, recipe["id"], body)
    assert saved.status_code == 201, saved.text


async def test_an_amount_never_lands_unchecked_on_a_food_swapped_in_meanwhile(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    recipe = await omelette(kitchen)
    line = await to_taste_line(kitchen, recipe["id"], FLOUR)
    kitchen.execute(
        "update public.foods set calories = 364, protein_g = 10, carbs_g = 76, "
        "fat_g = 1, nutrition_source = 'manual' where id = %s",
        (FLOUR,),
    )
    set_strict_macros(kitchen, True)
    checked = vars(service)["_require_line_numbers"]

    async def then_swap(*args: Any) -> None:
        await checked(*args)
        swap_behind_the_check(kitchen, recipe["id"], line, OWNER_ID, EGGS)

    monkeypatch.setattr(service, "_require_line_numbers", then_swap)
    body = {"action": "amount", "ingredient_id": line, "amount": 30, "unit": "g"}
    refused = await change_version(kitchen, recipe["id"], body)
    assert refused.status_code == 422, refused.text
    assert "just changed" in refused.json()["detail"]
    assert kitchen.rows(
        "select food_id::text, amount from public.recipe_variant_overrides "
        "where recipe_id = %s",
        (recipe["id"],),
    ) == [(EGGS, None)]


def give_numbers(real: RealDb, food_id: str) -> None:
    real.execute(
        "update public.foods set calories = 364, protein_g = 10, carbs_g = 76, "
        "fat_g = 1, nutrition_source = 'manual' where id = %s",
        (food_id,),
    )


async def flour_to_taste(real: RealDb) -> tuple[str, str, str]:
    """An omelette with flour to taste, flour with its four macros and eggs without,
    the flag on: the recipe, the flour line and a session."""
    recipe = await omelette(real)
    line = await to_taste_line(real, recipe["id"], FLOUR)
    give_numbers(real, FLOUR)
    set_strict_macros(real, True)
    return recipe["id"], line, await signed_in()


THIRTY = {"amount": 30, "unit": "g"}


async def edit_base(
    real: RealDb, recipe_id: str, line: str, body: dict[str, Any], token: str
) -> Any:
    path = api(f"/recipes/{recipe_id}/ingredients/{line}")
    return await call(real, "PATCH", path, body, token)


def refused_for_eggs(res: Any) -> None:
    assert res.status_code == 400, res.text
    assert res.json()["code"] == "needs_macros"
    assert res.json()["food_id"] == EGGS


async def test_a_base_swap_is_checked_for_a_version_with_an_amount(
    kitchen: RealDb,
) -> None:
    recipe, line, token = await flour_to_taste(kitchen)
    amount = {"action": "amount", "ingredient_id": line, **THIRTY}
    assert (await change_version(kitchen, recipe, amount, token)).status_code == 201
    before = table_state(kitchen)
    swap = {"food_id": EGGS}
    refused_for_eggs(await edit_base(kitchen, recipe, line, swap, token))
    assert table_state(kitchen) == before
    answered = await call_tool(
        OWNER,
        "update_recipe_ingredient",
        {"recipe_id": recipe, "ingredient_id": line, "food_id": EGGS},
    )
    assert answered["isError"] is True
    assert "Eggs needs its" in tool_text(answered)
    assert table_state(kitchen) == before
    saved = await edit_base(
        kitchen, recipe, line, {**swap, "macros": FLOUR_MACROS}, token
    )
    assert saved.status_code == 200, saved.text
    assert numbers(kitchen, EGGS) == (364, 10, 76, 1, "manual")


async def test_a_base_amount_is_checked_for_a_version_that_follows_it(
    kitchen: RealDb,
) -> None:
    recipe, line, token = await flour_to_taste(kitchen)
    swap = {"action": "food", "ingredient_id": line, "food_id": EGGS}
    assert (await change_version(kitchen, recipe, swap, token)).status_code == 201
    before = table_state(kitchen)
    refused_for_eggs(await edit_base(kitchen, recipe, line, THIRTY, token))
    # The numbers typed are the base line's food's, never the version's.
    typed = {**THIRTY, "macros": FLOUR_MACROS}
    refused_for_eggs(await edit_base(kitchen, recipe, line, typed, token))
    assert table_state(kitchen) == before
    answered = await call_tool(
        OWNER,
        "update_recipe_ingredient",
        {"recipe_id": recipe, "ingredient_id": line, **THIRTY},
    )
    assert answered["isError"] is True
    assert "Eggs needs its" in tool_text(answered)
    assert table_state(kitchen) == before
    set_strict_macros(kitchen, False)
    unchecked = await edit_base(kitchen, recipe, line, typed, token)
    assert unchecked.status_code == 200, unchecked.text


async def test_a_base_edit_goes_through_when_it_leaves_no_version_newly_measured(
    kitchen: RealDb,
) -> None:
    recipe, line, token = await flour_to_taste(kitchen)
    held = [
        # Already 30 g of eggs before the edit, and still that after it.
        (OWNER_ID, "food", 30, "g", EGGS),
        # To taste, whatever the base says.
        (MEMBER_ID, "amount", None, "g", None),
        # Without the line at all.
        (ADMIN_ID, "remove", None, None, None),
    ]
    for person, action, amount, unit, food_id in held:
        name = "Eggs" if food_id else None
        kitchen.execute(
            "insert into public.recipe_variant_overrides (household_id, recipe_id, "
            "user_id, ingredient_id, action, amount, unit, food_id, display_name) "
            "values (%s, %s, %s, %s, %s, %s, %s, %s, %s)",
            (HOUSEHOLD_ID, recipe, person, line, action, amount, unit, food_id, name),
        )
    measured = await edit_base(kitchen, recipe, line, THIRTY, token)
    assert measured.status_code == 200, measured.text
    to_taste = await edit_base(kitchen, recipe, line, {"amount": None}, token)
    assert to_taste.status_code == 200, to_taste.text
    swapped = await edit_base(kitchen, recipe, line, {"food_id": EGGS}, token)
    assert swapped.status_code == 200, swapped.text


async def both_at_once(
    real: RealDb,
    monkeypatch: pytest.MonkeyPatch,
    hook: str,
    token: str,
    first: tuple[str, str, Any],
    second: tuple[str, str, Any],
) -> tuple[Any, Any]:
    """``first``, held right after its ``hook`` until ``second`` waits on its lock (or
    has answered, when nothing made it wait), then both answers."""
    real_hook = vars(service)[hook]
    sent: list[asyncio.Future[Any]] = []

    async def send(client: Any, request: tuple[str, str, Any]) -> Any:
        method, path, body = request
        return await client.request(method, path, json=body)

    async with served(auth_app(real), real) as client:
        client.cookies.set("nm_session", token)
        outside = contextvars.copy_context()  # not inside the first's transaction

        async def then_the_other(*args: Any) -> Any:
            got = await real_hook(*args)
            if sent:
                return got
            other = outside.run(asyncio.ensure_future, send(client, second))
            sent.append(other)
            for _ in range(500):
                if other.done() or real.scalar(
                    "select count(*) from pg_stat_activity where "
                    "datname = current_database() and wait_event_type = 'Lock'"
                ):
                    return got
                await asyncio.sleep(0.02)
            raise AssertionError("the second request neither waited nor answered")

        monkeypatch.setattr(service, hook, then_the_other)
        done = await send(client, first)
        return done, await sent[0]


def swap_and_amount(
    recipe: str, line: str
) -> tuple[tuple[str, str, Any], tuple[str, str, Any]]:
    """The base line's swap to eggs, and a person's 30 g of that line."""
    return (
        ("PATCH", api(f"/recipes/{recipe}/ingredients/{line}"), {"food_id": EGGS}),
        (
            "POST",
            api(f"/recipes/{recipe}/variants/me/changes"),
            {"action": "amount", "ingredient_id": line, **THIRTY},
        ),
    )


async def test_a_version_amount_and_a_base_swap_at_once_leave_no_short_food_measured(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    recipe, line, token = await flour_to_taste(kitchen)
    swap, amount = swap_and_amount(recipe, line)
    version, base = await both_at_once(
        kitchen, monkeypatch, "_require_line_numbers", token, amount, swap
    )
    assert version.status_code == 201, version.text
    refused_for_eggs(base)


async def test_a_base_swap_and_a_version_amount_at_once_leave_no_short_food_measured(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    recipe, line, token = await flour_to_taste(kitchen)
    swap, amount = swap_and_amount(recipe, line)
    base, version = await both_at_once(
        kitchen, monkeypatch, "guard_base_edit", token, swap, amount
    )
    assert base.status_code == 200, base.text
    refused_for_eggs(version)


async def eggs_archived_under_a_version(real: RealDb) -> tuple[str, str, str]:
    """``flour_to_taste`` with a person's swap to eggs, which are then archived: the
    app lets a food go while a version uses it."""
    recipe, line, token = await flour_to_taste(real)
    swap = {"action": "food", "ingredient_id": line, "food_id": EGGS}
    assert (await change_version(real, recipe, swap, token)).status_code == 201
    path = f"/api/v1/foods/foods/{EGGS}"
    archived = await call(real, "PATCH", path, {"archived": True}, token)
    assert archived.status_code == 200, archived.text
    return recipe, line, token


async def test_a_base_amount_names_the_archived_food_a_version_would_measure(
    kitchen: RealDb,
) -> None:
    recipe, line, token = await eggs_archived_under_a_version(kitchen)
    before = table_state(kitchen)
    refused = await edit_base(kitchen, recipe, line, THIRTY, token)
    assert refused.status_code == 422, refused.text
    assert "Eggs is archived" in refused.json()["detail"]
    assert table_state(kitchen) == before


async def test_a_version_s_archived_food_that_lacks_nothing_stops_no_base_edit(
    kitchen: RealDb,
) -> None:
    recipe, line, token = await eggs_archived_under_a_version(kitchen)
    give_numbers(kitchen, EGGS)
    saved = await edit_base(kitchen, recipe, line, THIRTY, token)
    assert saved.status_code == 200, saved.text


async def test_a_version_s_archived_food_stops_no_base_edit_with_the_flag_off(
    kitchen: RealDb,
) -> None:
    recipe, line, token = await eggs_archived_under_a_version(kitchen)
    set_strict_macros(kitchen, False)
    typed = {**THIRTY, "macros": FLOUR_MACROS}
    saved = await edit_base(kitchen, recipe, line, typed, token)
    assert saved.status_code == 200, saved.text


async def test_an_amount_in_a_version_is_checked_over_mcp(kitchen: RealDb) -> None:
    recipe = await omelette(kitchen)
    line = await _line_of(kitchen, recipe["id"], EGGS)
    set_strict_macros(kitchen, True)
    before = table_state(kitchen)
    answered = await call_tool(
        OWNER,
        "set_recipe_variant",
        {
            "recipe_id": recipe["id"],
            "member_id": OWNER_ID,
            "action": "amount",
            "ingredient_id": line,
            "amount": 6,
            "unit": "each",
        },
    )
    assert answered["isError"] is True
    assert "Eggs needs its" in tool_text(answered)
    assert table_state(kitchen) == before


# ---- the recipes that read the food follow


async def test_macros_saved_by_an_add_move_the_planned_meals_of_every_recipe_that_reads_the_food(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    told: list[set[str]] = []

    async def follow(_actor: object, _household: str, ids: Any) -> None:
        told.append(set(ids))

    monkeypatch.setattr(recipe_follow, "_follow", follow)
    recipe = await omelette(kitchen)
    set_strict_macros(kitchen, True)
    res = await call(
        kitchen,
        "POST",
        api(f"/recipes/{recipe['id']}/ingredients"),
        {
            "food_id": FLOUR,
            "amount": 100,
            "unit": "g",
            "macros": FLOUR_MACROS,
        },
    )
    assert res.status_code == 201, res.text
    assert {FLOUR} in told or any(FLOUR in ids for ids in told)


async def test_a_meal_of_the_recipe_dated_today_reads_the_numbers_the_add_saved(
    kitchen: RealDb,
) -> None:
    recipe = await omelette(kitchen)
    logged = await call(
        kitchen,
        "POST",
        "/api/v1/nutrition/meals",
        {
            "meal_type": "lunch",
            "items": [{"recipe_id": recipe["id"], "portions": 1}],
        },
    )
    assert logged.status_code == 201, logged.text
    meal_id = logged.json()["meal"]["id"]
    before = kitchen.scalar(
        "select calories from public.meals where id = %s", (meal_id,)
    )
    set_strict_macros(kitchen, True)
    res = await call(
        kitchen,
        "POST",
        api(f"/recipes/{recipe['id']}/ingredients"),
        {
            "food_id": FLOUR,
            "amount": 200,
            "unit": "g",
            "macros": FLOUR_MACROS,
        },
    )
    assert res.status_code == 201, res.text
    after = kitchen.scalar(
        "select calories from public.meals where id = %s", (meal_id,)
    )
    assert (before or 0) < (after or 0)


# ---- an agent adds and edits through the tools


async def test_an_agent_adding_a_measured_line_for_a_short_food_is_told_what_to_do(
    kitchen: RealDb,
) -> None:
    recipe = await omelette(kitchen)
    set_strict_macros(kitchen, True)
    answered = await call_tool(
        OWNER,
        "add_recipe_ingredient",
        {"recipe_id": recipe["id"], "food_id": FLOUR, "amount": 100, "unit": "g"},
    )
    assert answered["isError"] is True
    said = tool_text(answered)
    assert said.startswith(
        "Error: Flour needs its calories, protein, carbs and fat before it can be used."
    )
    assert f"food_id {FLOUR}" in said
    assert "upsert_food" in said


async def test_an_agent_adds_the_same_line_with_the_flag_off(kitchen: RealDb) -> None:
    recipe = await omelette(kitchen)
    set_strict_macros(kitchen, False)
    answered = await call_tool(
        OWNER,
        "add_recipe_ingredient",
        {"recipe_id": recipe["id"], "food_id": FLOUR, "amount": 100, "unit": "g"},
    )
    assert not answered.get("isError")


async def test_an_agent_adding_a_to_taste_line_is_not_asked_for_numbers(
    kitchen: RealDb,
) -> None:
    recipe = await omelette(kitchen)
    set_strict_macros(kitchen, True)
    answered = await call_tool(
        OWNER,
        "add_recipe_ingredient",
        {"recipe_id": recipe["id"], "name": "Salt flakes"},
    )
    assert not answered.get("isError"), tool_text(answered)


async def test_an_agent_changing_a_line_to_a_short_food_is_refused(
    kitchen: RealDb,
) -> None:
    recipe = await omelette(kitchen)
    line = await _line_of(kitchen, recipe["id"], MILK)
    set_strict_macros(kitchen, True)
    answered = await call_tool(
        OWNER,
        "update_recipe_ingredient",
        {"recipe_id": recipe["id"], "ingredient_id": line, "food_id": FLOUR},
    )
    assert answered["isError"] is True
    assert "Flour needs its" in tool_text(answered)
    assert numbers(kitchen, FLOUR) == (None, None, None, None, None)


async def test_macros_need_the_right_to_edit_foods_on_every_route_that_takes_them(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    from foodable_api.core import permissions

    recipe = await omelette(kitchen)
    line = await _line_of(kitchen, recipe["id"], EGGS)
    base = f"/recipes/{recipe['id']}"
    sent = {"macros": FLOUR_MACROS}
    routes = [
        ("POST", f"{base}/ingredients", {"food_id": FLOUR, "amount": 100, "unit": "g"}),
        ("PATCH", f"{base}/ingredients/{line}", {"amount": 6}),
        (
            "POST",
            f"{base}/variants/me/changes",
            {"action": "add", "food_id": FLOUR, "amount": 30, "unit": "g"},
        ),
        ("POST", f"{base}/mention-ingredients", {"key": "egg"}),
    ]
    token = await signed_in()
    monkeypatch.setattr(
        permissions,
        "ROLE_ACTIONS",
        {
            role: tuple(a for a in actions if a != "food.edit")
            for role, actions in permissions.ROLE_ACTIONS.items()
        },
    )
    before = table_state(kitchen)
    for method, path, body in routes:
        res = await call(kitchen, method, api(path), {**body, **sent}, token)
        assert res.status_code == 403, (method, path, res.text)
        assert res.json()["code"] == "forbidden"
    assert table_state(kitchen) == before


# ---- the food a step mentions


async def imported(steps: str) -> str:
    made = await service.import_recipe_from_text(
        OWNER,
        household_id=HOUSEHOLD_ID,
        creator_id=OWNER_ID,
        text=f"Rice\n{steps}",
        instructions=steps,
        instructions_given=True,
        name="Fried rice",
        yield_portions=2,
        lines=(service.ImportLine("rice", 200, "g"),),
    )
    return made.recipe.id


async def add_mention(
    recipe_id: str, macros: Any = None, check_numbers: bool = True
) -> Any:
    return await service.add_mentioned_ingredient(
        OWNER,
        HOUSEHOLD_ID,
        recipe_id,
        "egg",
        check_numbers=check_numbers,
        macros=macros,
    )


@pytest.fixture
def mentions_for_macros(real_db: RealDb) -> RealDb:
    seed_household(real_db)
    return real_db


async def test_a_mentioned_food_without_numbers_is_refused_and_not_made(
    mentions_for_macros: RealDb,
) -> None:
    recipe_id = await imported("Fry the rice.\nAdd 2 lightly beaten eggs and stir.")
    set_strict_macros(mentions_for_macros, True)
    before = table_state(mentions_for_macros)
    with pytest.raises(ApiError) as refused:
        await add_mention(recipe_id)
    assert refused.value.code == Code.needs_macros
    assert refused.value.ext["food_id"] is None
    assert refused.value.ext["missing"] == FOUR
    assert table_state(mentions_for_macros) == before


async def test_a_mentioned_food_is_added_with_macros_and_without_the_flag(
    mentions_for_macros: RealDb,
) -> None:
    recipe_id = await imported("Fry the rice.\nAdd 2 lightly beaten eggs and stir.")
    set_strict_macros(mentions_for_macros, True)
    from foodable_api.domains.foods.service import MacroInput

    added = await add_mention(recipe_id, MacroInput(**FLOUR_MACROS))
    assert added.quantity is not None
    saved = mentions_for_macros.rows(
        "select calories::float8, nutrition_source from public.foods where id = %s",
        (added.food_id,),
    )
    assert saved == [(364, "manual")]


async def test_a_mentioned_food_is_added_without_numbers_while_the_flag_is_off(
    mentions_for_macros: RealDb,
) -> None:
    recipe_id = await imported("Fry the rice.\nAdd 2 lightly beaten eggs and stir.")
    added = await add_mention(recipe_id)
    assert added.quantity is not None
    assert numbers(mentions_for_macros, added.food_id) == (None, None, None, None, None)


# ============================================================================
# What is already set up is not checked while ``strict-macros`` is on: cooking a recipe
# and logging it for people read a food without numbers as unknown, as they always did.
# ============================================================================


@pytest.fixture
async def omelette_without_numbers(kitchen: RealDb) -> tuple[RealDb, str]:
    """A recipe of two foods that have no numbers, made while the flag is off, with the
    flag then on."""
    _seed(kitchen)
    kitchen.execute(
        "update public.foods set calories = null, protein_g = null, carbs_g = null, "
        "fat_g = null where id in (%s, %s)",
        (EGGS, MILK),
    )
    set_strict_macros(kitchen, False)
    recipe = await omelette(kitchen)
    await stock_into_kitchen(kitchen, EGGS, 10, "each")
    await stock_into_kitchen(kitchen, MILK, 1000, "ml")
    set_strict_macros(kitchen, True)
    return kitchen, recipe["id"]


async def test_cooking_a_recipe_of_foods_without_numbers_works_with_the_flag_on(
    omelette_without_numbers: tuple[RealDb, str],
) -> None:
    real, recipe = omelette_without_numbers
    result = await call_tool(
        OWNER,
        "cook_recipe",
        {
            "recipe_id": recipe,
            "portions_by_member": [{"user_id": OWNER_ID, "portions": 1}],
        },
    )
    assert not failed(result), tool_text(result)
    assert len(result["structuredContent"]["meal_ids"]) == 1
    assert real.rows(
        "select food_id::text, amount::float8 from public.fridge_items order by 1"
    ) == [(EGGS, 8.0), (MILK, 950.0)]
    assert (
        real.scalar("select count(*) from public.foods where calories is not null") == 0
    )


async def test_logging_a_recipe_for_people_works_with_the_flag_on(
    omelette_without_numbers: tuple[RealDb, str],
) -> None:
    real, recipe = omelette_without_numbers
    before = real.scalar("select count(*) from public.meals")
    result = await call_tool(
        OWNER,
        "log_recipe_for_people",
        {
            "recipe_id": recipe,
            "date": plan_day(1),
            "meal_type": "dinner",
            "portions_by_member": [{"user_id": OWNER_ID, "portions": 1}],
        },
    )
    assert not failed(result), tool_text(result)
    assert real.scalar("select count(*) from public.meals") > before
    assert (
        real.scalar("select count(*) from public.meals where calories is not null") == 0
    )


async def test_logging_a_portion_of_a_recipe_works_with_the_flag_on(
    omelette_without_numbers: tuple[RealDb, str],
) -> None:
    real, recipe = omelette_without_numbers
    result = await call_tool(
        OWNER, "log_recipe_portion", {"recipe_id": recipe, "portions": 1}
    )
    assert not failed(result), tool_text(result)
    assert real.scalar("select count(*) from public.meals") == 1


# ============================================================================
# Round two: ``macros`` sent with a to-taste line are saved on a short food (the line
# itself stays unchecked), and the Saved bulk delete archives foods in one order.
# ============================================================================


@pytest.mark.parametrize("strict", [True, False])
async def test_macros_sent_with_a_to_taste_line_are_saved_on_a_short_food(
    kitchen: RealDb, strict: bool
) -> None:
    recipe = await omelette(kitchen)
    set_strict_macros(kitchen, strict)
    res = await call(
        kitchen,
        "POST",
        api(f"/recipes/{recipe['id']}/ingredients"),
        {"food_id": FLOUR, "macros": FLOUR_MACROS},
    )
    assert res.status_code == 201, res.text
    assert res.json()["quantity"] is None
    assert numbers(kitchen, FLOUR) == (364, 10, 76, 1, "manual")


@pytest.mark.parametrize("strict", [True, False])
async def test_macros_sent_with_a_to_taste_line_for_a_new_name_make_the_food_with_them(
    kitchen: RealDb, strict: bool
) -> None:
    recipe = await omelette(kitchen)
    set_strict_macros(kitchen, strict)
    res = await call(
        kitchen,
        "POST",
        api(f"/recipes/{recipe['id']}/ingredients"),
        {"name": "Salt flakes", "macros": FLOUR_MACROS},
    )
    assert res.status_code == 201, res.text
    assert kitchen.rows(
        "select calories::float8, protein_g::float8 from public.foods "
        "where name = 'Salt flakes'"
    ) == [(364, 10)]


async def test_a_to_taste_line_with_macros_leaves_a_food_that_has_numbers_as_it_is(
    kitchen: RealDb,
) -> None:
    recipe = await omelette(kitchen)
    set_strict_macros(kitchen, True)
    kitchen.execute(
        "update public.foods set calories = 100, protein_g = 1, carbs_g = 2, "
        "fat_g = 3, nutrition_source = 'manual' where id = %s",
        (FLOUR,),
    )
    res = await call(
        kitchen,
        "POST",
        api(f"/recipes/{recipe['id']}/ingredients"),
        {"food_id": FLOUR, "macros": FLOUR_MACROS},
    )
    assert res.status_code == 201, res.text
    assert numbers(kitchen, FLOUR) == (100, 1, 2, 3, "manual")


async def test_bad_macros_sent_with_a_to_taste_line_are_refused_and_save_nothing(
    kitchen: RealDb,
) -> None:
    recipe = await omelette(kitchen)
    set_strict_macros(kitchen, False)
    token = await signed_in()
    before = table_state(kitchen)
    res = await call(
        kitchen,
        "POST",
        api(f"/recipes/{recipe['id']}/ingredients"),
        {"food_id": FLOUR, "macros": {**FLOUR_MACROS, "protein_g": "-1"}},
        token,
    )
    assert res.status_code == 422, res.text
    assert table_state(kitchen) == before


async def test_a_line_made_to_taste_with_macros_saves_them_on_its_short_food(
    kitchen: RealDb,
) -> None:
    recipe = await omelette(kitchen)
    set_strict_macros(kitchen, False)
    added = await call(
        kitchen,
        "POST",
        api(f"/recipes/{recipe['id']}/ingredients"),
        {"food_id": FLOUR, "amount": 100, "unit": "g"},
    )
    assert added.status_code == 201, added.text
    set_strict_macros(kitchen, True)
    res = await call(
        kitchen,
        "PATCH",
        api(f"/recipes/{recipe['id']}/ingredients/{added.json()['id']}"),
        {"amount": None, "macros": FLOUR_MACROS},
    )
    assert res.status_code == 200, res.text
    assert res.json()["quantity"] is None
    assert numbers(kitchen, FLOUR) == (364, 10, 76, 1, "manual")


# ---- the Saved bulk delete archives foods in the order a batch of foods does

OATS = "00000000-0000-4000-8000-0f0000000001"
MILL_OATS = "00000000-0000-4000-8000-0f0000000002"


@pytest.mark.parametrize("with_a_recipe", [True, False])
async def test_a_bulk_archive_of_a_product_listed_before_its_food_goes_with_or_without_a_recipe(
    kitchen: RealDb, with_a_recipe: bool
) -> None:
    """A plain food with no numbers of its own and one product, its usual, that has all
    four: with the flag on a plain food is archived before the products filed under it,
    whether or not a recipe is in the selection."""
    kitchen.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "default_unit) values (%s, %s, 'food', 'Oats', 'oats', 'g')",
        (OATS, HOUSEHOLD_ID),
    )
    kitchen.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "default_unit, calories, protein_g, carbs_g, fat_g, generic_food_id) values "
        "(%s, %s, 'food', 'Mill Oats', 'mill oats', 'g', 380, 13, 60, 7, %s)",
        (MILL_OATS, HOUSEHOLD_ID, OATS),
    )
    kitchen.execute(
        "update public.foods set usual_product_id = %s where id = %s",
        (MILL_OATS, OATS),
    )
    body: dict[str, Any] = {"food_ids": [MILL_OATS, OATS]}
    if with_a_recipe:
        body["recipe_ids"] = [(await omelette(kitchen))["id"]]
    set_strict_macros(kitchen, True)
    res = await call(kitchen, "POST", "/api/v1/foods/saved-archives", body)
    assert res.status_code == 200, res.text
    assert res.json()["status"] == "applied"
    assert (
        kitchen.scalar(
            "select count(*) from public.foods where id in (%s, %s) "
            "and archived_at is not null",
            (OATS, MILL_OATS),
        )
        == 2
    )


async def test_a_bulk_archive_with_a_recipe_keeps_the_picked_order_with_the_flag_off(
    kitchen: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    for food in (EGGS, MILK, FLOUR):
        kitchen.execute(
            "update public.foods set calories = 1, protein_g = 1, carbs_g = 1, "
            "fat_g = 1 where id = %s",
            (food,),
        )
    # Flour is a product of eggs: picked first, it is archived first with the flag off.
    kitchen.execute(
        "update public.foods set generic_food_id = %s where id = %s", (EGGS, FLOUR)
    )
    set_strict_macros(kitchen, False)
    archived: list[str] = []
    update_food = foods_service.update_food

    async def watching(store: Any, household_id: str, food_id: str, patch: Any) -> Any:
        archived.append(food_id)
        return await update_food(store, household_id, food_id, patch)

    monkeypatch.setattr(foods_service, "update_food", watching)
    body = {
        "food_ids": [FLOUR, EGGS, MILK],
        "recipe_ids": [(await omelette(kitchen))["id"]],
    }
    res = await call(kitchen, "POST", "/api/v1/foods/saved-archives", body)
    assert res.status_code == 200, res.text
    assert archived == [FLOUR, EGGS, MILK]


# --- Drafts and numbers (strict-macros) ---------------------------------------
# A draft needs its measured lines' foods to have all four macros while the flag is on;
# a shared recipe carries the numbers its foods really have, and the receiver files
# borrowed ones as Open Food Facts numbers.

STEPS = "1. Simmer"
FOUR_MACROS = {"calories": 364, "protein_g": 10, "carbs_g": 76, "fat_g": 1}


@pytest.fixture
def house(real_db: RealDb) -> RealDb:
    seed_household(real_db)
    return real_db


async def _draft(*lines: service.ImportLine, name: str = "Imported soup") -> str:
    """A draft of these lines (Leek by default), on foods the household already has:
    these tests turn ``strict-macros`` on first, and then an import finds a food for a
    measured line or leaves it unresolved."""
    await household_has_foods(
        *(
            i.name
            for i in lines or (service.ImportLine("Leek"),)
            if not i.food_id and not i.barcode
        )
    )
    made = await service.import_recipe_from_text(
        OWNER,
        household_id=HOUSEHOLD_ID,
        creator_id=OWNER_ID,
        text="pasted",
        instructions=STEPS,
        instructions_given=True,
        name=name,
        lines=lines or (service.ImportLine("Leek", 1, "g"),),
    )
    return made.recipe.id


async def _plain_food(name: str) -> str:
    from foodable_api.core.db import run
    from foodable_api.domains.foods.repository import FoodsStore

    async with run(OWNER) as tx:
        food = await foods_service.find_or_create_manual_food(
            FoodsStore(tx), HOUSEHOLD_ID, "food", name
        )
    return food.id


async def _food_with_numbers(real: RealDb, name: str) -> str:
    food_id = await _plain_food(name)
    real.execute(
        "update public.foods set calories = 143, protein_g = 12.6, carbs_g = 0.7, "
        "fat_g = 9.5, nutrition_source = 'manual' where id = %s",
        (food_id,),
    )
    return food_id


async def _save(recipe_id: str) -> tuple[bool, list[service.Problem]]:
    saved, _, problems, _ = await service.save_recipe_draft(
        service.Db(OWNER), HOUSEHOLD_ID, recipe_id
    )
    return saved, problems


def _codes(problems: list[service.Problem]) -> list[str]:
    return [p.code for p in problems]


async def _rest(real: RealDb, method: str, path: str, body: Any = None) -> Any:
    token = await create_session(OWNER_ID, None, None)
    async with served(auth_app(real), real) as client:
        client.cookies.set("nm_session", token)
        return await client.request(method, path, json=body)


def _food_of(real: RealDb, recipe_id: str, name: str) -> str:
    return str(
        real.scalar(
            "select f.id from public.recipe_ingredients i "
            "join public.foods f on f.id = i.food_id "
            "where i.recipe_id = %s and f.name = %s",
            (recipe_id, name),
        )
    )


# ---- the pure check

_H = "h"


def _draft_recipe(**over: Any) -> service.Recipe:
    base = service.Recipe(
        id="r",
        household_id=_H,
        creator_id="u",
        name="Soup",
        yield_portions=2,
        instructions=STEPS,
        source_url=None,
        tags=(),
        notes=None,
        prep_minutes=None,
        cook_minutes=None,
        verification="unverified",
        draft_expires_at="2030-01-01T00:00:00.000Z",
        updated_at="2030-01-01T00:00:00.000Z",
    )
    return dataclasses.replace(base, **over)


def _draft_line(
    line_id: str,
    food_id: str,
    amount: float | None = 1,
    unit: str = "g",
    *,
    name: str | None = None,
) -> service.Ingredient:
    return service.Ingredient(
        id=line_id,
        household_id=_H,
        recipe_id="r",
        display_name=name or f"name of {line_id}",
        quantity=None if amount is None else service.Quantity(amount, unit),
        food_id=food_id,
        sort_order=0,
        note="to taste" if amount is None else None,
    )


ALL_FOUR = ("calories", "protein_g", "carbs_g", "fat_g")


def _short(
    *food_ids: str, lacking: tuple[str, ...] = ALL_FOUR, of: str | None = None
) -> dict[str, foods_service.ShortFood]:
    """What a caller that checks a draft passes: each short food by id, as
    ``short_food_of`` describes it."""
    return {
        food_id: foods_service.ShortFood(
            f"Food {food_id}", lacking, f"row-{food_id}", of
        )
        for food_id in food_ids
    }


def test_a_draft_names_each_measured_line_whose_food_is_short_and_no_to_taste_line() -> (
    None
):
    lines = [
        _draft_line("measured-short", "short"),
        _draft_line("measured-ok", "fine"),
        _draft_line("taste-short", "short", None),
    ]
    problems = service.verify_recipe(
        _draft_recipe(), lines, None, short_foods=_short("short")
    )
    assert [(p.code, p.ingredient_id) for p in problems] == [
        ("ingredient_no_macros", "measured-short")
    ]
    assert "name of measured-short" in problems[0].message


def test_a_saved_recipe_is_never_named_even_when_the_ids_are_passed() -> None:
    lines = [_draft_line("measured-short", "short")]
    named = service.verify_recipe(
        _draft_recipe(), lines, None, short_foods=_short("short")
    )
    assert [p.code for p in named] == ["ingredient_no_macros"]
    problems = service.verify_recipe(
        _draft_recipe(verification="verified", draft_expires_at=None),
        lines,
        None,
        short_foods=_short("short"),
    )
    assert problems == []


def test_a_check_with_no_ids_is_the_check_it_always_was() -> None:
    assert (
        service.verify_recipe(
            _draft_recipe(), [_draft_line("measured-short", "short")], None
        )
        == []
    )


def test_a_line_in_a_person_s_version_of_a_draft_is_named_like_any_line() -> None:
    swapped = _draft_line("base-line", "short")
    added = _draft_line("their-own", "short", 20)
    problems = service.verify_recipe(
        _draft_recipe(),
        [_draft_line("base-line", "fine")],
        None,
        short_foods=_short("short"),
        variant_lines=[swapped, added, _draft_line("their-taste", "short", None)],
    )
    assert [(p.code, p.ingredient_id) for p in problems] == [
        ("ingredient_no_macros", "base-line"),
        ("ingredient_no_macros", "their-own"),
    ]


def test_a_line_two_people_re_measure_is_named_once_and_as_the_recipe_s_own() -> None:
    line = _draft_line("line", "leek", name="Leek")
    said = _named(
        _short("leek"),
        base=[line],
        version=[dataclasses.replace(line, quantity=n) for n in (2, 3)],
    )
    assert said.endswith("or swap the line to another food.")
    assert "version" not in said


def _named(
    short: dict[str, foods_service.ShortFood],
    *,
    base: list[service.Ingredient] | None = None,
    version: list[service.Ingredient] | None = None,
    archived: frozenset[str] = frozenset(),
) -> str:
    problems = service.verify_recipe(
        _draft_recipe(),
        base or [],
        None,
        short_foods=short,
        archived_food_ids=archived,
        variant_lines=version or [],
    )
    named = [p for p in problems if p.code == "ingredient_no_macros"]
    assert len(named) == 1
    return named[0].message


def test_a_short_usual_product_is_named_the_way_the_refusal_names_it_with_what_it_lacks() -> (
    None
):
    short = {
        "leek": foods_service.ShortFood(
            "Leek bunch", ("protein_g", "carbs_g", "fat_g"), "bunch", "Leek"
        )
    }
    said = _named(short, base=[_draft_line("line", "leek")])
    assert "Leek bunch (the usual of Leek) needs its protein, carbs and fat." in said
    assert "calories" not in said
    assert "Give that product its numbers, or swap the line to another food." in said


def test_a_food_with_some_of_its_numbers_is_told_only_what_it_lacks() -> None:
    short = {"leek": foods_service.ShortFood("Leek", ("fat_g",), "leek")}
    said = _named(short, base=[_draft_line("line", "leek", name="Leek")])
    assert said == (
        "Leek needs its fat. Give the food its numbers, or swap the line to another "
        "food."
    )


def test_a_line_the_food_has_another_name_than_is_named_with_the_row_to_fill() -> None:
    """After a merge the line still reads Leek while its food is Beetroot: the problem
    says which row to give numbers to, as it does for a usual product."""
    short = {
        "beet": foods_service.ShortFood(
            "Beetroot", ("protein_g", "carbs_g", "fat_g"), "beet"
        )
    }
    said = _named(short, base=[_draft_line("line", "beet", name="Leek")])
    assert said == (
        "Leek: Beetroot needs its protein, carbs and fat. Give the food its numbers, "
        "or swap the line to another food."
    )


def test_a_line_named_like_its_food_in_another_case_or_spacing_has_no_prefix() -> None:
    short = {"leek": foods_service.ShortFood("Leek", ("fat_g",), "leek")}
    for line_name in ("leek", "LEEK", "  Leek ", "Leek"):
        said = _named(short, base=[_draft_line("line", "leek", name=line_name)])
        assert said.startswith(f"{line_name} needs its fat."), said
    spaced = {"two": foods_service.ShortFood("Green  Onion", ("fat_g",), "two")}
    said = _named(spaced, base=[_draft_line("line", "two", name="green onion")])
    assert said.startswith("green onion needs its fat."), said


def test_the_archived_and_the_version_texts_name_a_food_that_has_another_name() -> None:
    beet = {
        "beet": foods_service.ShortFood(
            "Beetroot", ("protein_g", "carbs_g", "fat_g"), "beet"
        )
    }
    archived = _named(
        beet,
        base=[_draft_line("line", "beet", name="Leek")],
        archived=frozenset({"beet"}),
    )
    assert archived == (
        "Leek: Beetroot needs its protein, carbs and fat. It is archived. Swap the "
        "line to another food or remove it."
    )
    theirs = _named(beet, version=[_draft_line("line", "beet", name="Leek")])
    assert theirs == (
        "Leek: Beetroot needs its protein, carbs and fat. Give the food its numbers, "
        "or the person whose version it is or the household's owner can swap the line "
        "to another food."
    )
    theirs_archived = _named(
        beet,
        version=[_draft_line("line", "beet", name="Leek")],
        archived=frozenset({"beet"}),
    )
    assert theirs_archived.startswith(
        "Leek: Beetroot needs its protein, carbs and fat."
    )
    assert "own version of the recipe" in theirs_archived


def test_an_archived_food_s_line_offers_only_a_swap_or_a_removal() -> None:
    said = _named(
        _short("gone"),
        base=[_draft_line("line", "gone")],
        archived=frozenset({"gone"}),
    )
    assert "archived" in said
    assert "Swap the line to another food or remove it." in said
    assert "restore" not in said
    assert "Give the food its numbers" not in said


def test_an_archived_food_in_a_person_s_version_is_theirs_or_the_owner_s_to_swap() -> (
    None
):
    said = _named(
        _short("gone"),
        version=[_draft_line("line", "gone")],
        archived=frozenset({"gone"}),
    )
    assert "archived" in said
    assert "own version of the recipe" in said
    assert (
        "that person or the household's owner can swap it to another food or remove it"
        in said
    )
    assert "only" not in said
    assert "restore" not in said
    base_said = _named(
        _short("gone"),
        base=[_draft_line("line", "gone")],
        archived=frozenset({"gone"}),
    )
    assert "own version" not in base_said


# ---- saving a draft


async def test_a_draft_with_a_short_food_stays_a_draft_and_names_the_line(
    house: RealDb,
) -> None:
    set_strict_macros(house, True)
    recipe_id = await _draft()
    saved, problems = await _save(recipe_id)
    assert not saved
    assert _codes(problems) == ["ingredient_no_macros"]
    assert "Leek" in problems[0].message
    assert house.scalar(
        "select verification from public.recipes where id = %s", (recipe_id,)
    ) == ("unverified")
    answer = await _rest(house, "POST", f"/api/v1/recipes/recipes/{recipe_id}/save")
    assert answer.status_code == 200, answer.text
    body = answer.json()
    assert body["saved"] is False
    assert body["recipe"]["verification"] == "unverified"
    assert any("Leek" in message for message in body["problems"])


def test_an_import_s_headline_counts_each_ingredient_that_needs_numbers() -> None:
    def problem(code: str, line: str | None) -> service.Problem:
        return service.Problem(cast("Any", code), "", line, None)

    short = [problem("ingredient_no_macros", line) for line in ("a", "b", "c")]
    amount = problem("ingredient_no_amount", "d")
    unread = problem("unresolved_lines", None)
    assert service.import_review_count(short[:1]) == "1 ingredient"
    assert service.import_review_count(short) == "3 ingredients"
    assert service.import_review_count([amount, *short]) == "4 ingredients"
    assert service.import_review_count([unread, *short]) == "3 ingredients"
    # Two people's versions of one line are one ingredient to check.
    assert service.import_review_count([*short, short[0]]) == "3 ingredients"


async def test_a_link_imported_again_says_what_its_draft_still_needs(
    house: RealDb,
) -> None:
    set_strict_macros(house, True)
    recipe_id = await _draft()
    url = "https://example.com/soup"
    house.execute(
        "update public.recipes set source_url = %s where id = %s", (url, recipe_id)
    )
    _saved, problems = await _save(recipe_id)
    again = await service.import_recipe_from_url(
        OWNER,
        household_id=HOUSEHOLD_ID,
        creator_id=OWNER_ID,
        url=url,
        fetcher=cast("Any", None),  # a link already imported is never fetched
        readers={},
    )
    assert (again.status, again.recipe_id) == ("duplicate", recipe_id)
    assert _codes(problems) == ["ingredient_no_macros"]
    assert list(again.problems) == problems


async def test_a_supply_is_never_asked_for_numbers(house: RealDb) -> None:
    """The write check leaves supplies out, so the draft's and the share's do too."""
    from foodable_api.core.db import run
    from foodable_api.domains.foods.repository import FoodsStore

    set_strict_macros(house, True)
    recipe_id = await _draft()
    leek = _food_of(house, recipe_id, "Leek")

    async def share_is_short() -> bool:
        async with run(OWNER) as tx:
            return await service._line_foods_short(  # pyright: ignore[reportPrivateUsage]
                FoodsStore(tx), HOUSEHOLD_ID, [leek]
            )

    assert await share_is_short()
    house.execute("update public.foods set kind = 'supply' where id = %s", (leek,))
    assert not await share_is_short()
    assert (await _save(recipe_id)) == (True, [])


async def test_the_same_draft_saves_with_the_flag_off(house: RealDb) -> None:
    set_strict_macros(house, False)
    saved, problems = await _save(await _draft())
    assert (saved, problems) == (True, [])


async def test_a_to_taste_line_with_no_numbers_never_holds_a_draft(
    house: RealDb,
) -> None:
    set_strict_macros(house, True)
    recipe_id = await _draft(service.ImportLine("Salt", note="to taste"))
    saved, problems = await _save(recipe_id)
    assert (saved, problems) == (True, [])


async def test_a_draft_saves_once_the_line_s_food_is_given_its_four_macros(
    house: RealDb,
) -> None:
    set_strict_macros(house, True)
    recipe_id = await _draft()
    assert not (await _save(recipe_id))[0]
    leek = _food_of(house, recipe_id, "Leek")
    typed = await _rest(house, "PATCH", f"/api/v1/foods/foods/{leek}", FOUR_MACROS)
    assert typed.status_code == 200, typed.text
    saved, problems = await _save(recipe_id)
    assert (saved, problems) == (True, [])
    assert house.scalar(
        "select verification from public.recipes where id = %s", (recipe_id,)
    ) == ("verified")


async def test_the_check_takes_the_numbers_a_food_reads_not_only_its_own_columns(
    house: RealDb,
) -> None:
    """A food with no numbers of its own that reads a usual product's passes."""
    set_strict_macros(house, True)
    recipe_id = await _draft()
    leek = _food_of(house, recipe_id, "Leek")
    product = "00000000-0000-4000-8000-0f0000000001"
    house.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "generic_food_id, calories, protein_g, carbs_g, fat_g, nutrition_source) "
        "values (%s, %s, 'food', 'Leek bunch', 'leek bunch', %s, 61, 1.5, 14, 0.3, "
        "'manual')",
        (product, HOUSEHOLD_ID, leek),
    )
    house.execute(
        "update public.foods set usual_product_id = %s where id = %s", (product, leek)
    )
    assert (await _save(recipe_id))[0]


async def test_a_draft_whose_short_food_is_archived_says_how_to_go_on(
    house: RealDb,
) -> None:
    set_strict_macros(house, True)
    recipe_id = await _draft()
    leek = _food_of(house, recipe_id, "Leek")
    house.execute("update public.foods set archived_at = now() where id = %s", (leek,))
    saved, problems = await _save(recipe_id)
    assert not saved
    assert _codes(problems) == ["ingredient_no_macros"]
    assert "archived" in problems[0].message
    assert "swap" in problems[0].message.lower()
    # Nothing in the api restores an archived food, so the text does not offer it.
    assert "restore" not in problems[0].message.lower()
    # The way out: swap the line to a food that has its numbers, and it saves.
    line = house.scalar(
        "select id from public.recipe_ingredients where recipe_id = %s", (recipe_id,)
    )
    eggs = str(
        house.scalar("select id from public.foods where name = 'Eggs'")
        or await _food_with_numbers(house, "Eggs")
    )
    swapped = await _rest(
        house,
        "PATCH",
        f"/api/v1/recipes/recipes/{recipe_id}/ingredients/{line}",
        {"food_id": eggs},
    )
    assert swapped.status_code == 200, swapped.text
    assert (await _save(recipe_id))[0]


async def test_a_draft_whose_food_has_some_of_its_numbers_is_told_what_it_lacks(
    house: RealDb,
) -> None:
    set_strict_macros(house, True)
    recipe_id = await _draft()
    leek = _food_of(house, recipe_id, "Leek")
    house.execute(
        "update public.foods set calories = 61, nutrition_source = 'manual' "
        "where id = %s",
        (leek,),
    )
    saved, problems = await _save(recipe_id)
    assert not saved
    assert _codes(problems) == ["ingredient_no_macros"]
    assert "needs its protein, carbs and fat." in problems[0].message
    assert "calories" not in problems[0].message


async def test_a_draft_whose_usual_product_is_short_names_the_row_to_fill(
    house: RealDb,
) -> None:
    """Typing numbers on the plain food changes nothing while its usual product is
    the short row, so the problem names the product, and saving works once that has
    its numbers."""
    set_strict_macros(house, True)
    recipe_id = await _draft()
    leek = _food_of(house, recipe_id, "Leek")
    bunch = "00000000-0000-4000-8000-0f0000000009"
    house.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "generic_food_id, calories, nutrition_source) "
        "values (%s, %s, 'food', 'Leek bunch', 'leek bunch', %s, 61, 'manual')",
        (bunch, HOUSEHOLD_ID, leek),
    )
    house.execute(
        "update public.foods set usual_product_id = %s where id = %s", (bunch, leek)
    )
    saved, problems = await _save(recipe_id)
    assert not saved
    assert _codes(problems) == ["ingredient_no_macros"]
    said = problems[0].message
    assert "Leek bunch (the usual of Leek) needs its protein, carbs and fat." in said
    typed = await _rest(house, "PATCH", f"/api/v1/foods/foods/{bunch}", FOUR_MACROS)
    assert typed.status_code == 200, typed.text
    assert (await _save(recipe_id)) == (True, [])


async def test_a_line_whose_food_was_merged_into_another_names_the_row_to_fill(
    house: RealDb,
) -> None:
    """A merge leaves the line reading Leek while its food is Beetroot, so the problem
    says which row to give numbers to."""
    from foodable_api.core.db import run
    from foodable_api.domains.foods.repository import FoodsStore

    set_strict_macros(house, True)
    recipe_id = await _draft()
    leek = _food_of(house, recipe_id, "Leek")
    beet = await _plain_food("Beetroot")
    async with run(OWNER) as tx:
        await foods_service.merge_foods(FoodsStore(tx), HOUSEHOLD_ID, beet, leek)
    saved, problems = await _save(recipe_id)
    assert not saved
    assert [p.message for p in problems] == [
        "Leek: Beetroot needs its calories, protein, carbs and fat. Give the food its "
        "numbers, or swap the line to another food."
    ]
    typed = await _rest(house, "PATCH", f"/api/v1/foods/foods/{beet}", FOUR_MACROS)
    assert typed.status_code == 200, typed.text
    assert (await _save(recipe_id)) == (True, [])


async def test_a_line_two_people_swap_to_two_short_foods_names_both(
    house: RealDb,
) -> None:
    """Every person's version of a draft is looked at, not the first person's alone."""
    recipe_id = await _draft()
    leek = _food_of(house, recipe_id, "Leek")
    house.execute(
        "update public.foods set calories = 61, protein_g = 1.5, carbs_g = 14, "
        "fat_g = 0.3, nutrition_source = 'manual' where id = %s",
        (leek,),
    )
    line = str(
        house.scalar(
            "select id from public.recipe_ingredients where recipe_id = %s",
            (recipe_id,),
        )
    )
    db = service.Db(OWNER)
    for user_id, name in ((OWNER_ID, "Flour"), (MEMBER_ID, "Rice")):
        await service.set_recipe_variant(
            db,
            household_id=HOUSEHOLD_ID,
            recipe_id=recipe_id,
            user_id=user_id,
            action="food",
            ingredient_id=line,
            food_id=await _plain_food(name),
        )
    set_strict_macros(house, True)
    saved, problems = await _save(recipe_id)
    assert not saved
    assert _codes(problems) == ["ingredient_no_macros", "ingredient_no_macros"]
    said = " ".join(p.message for p in problems)
    assert "Flour needs its" in said
    assert "Rice needs its" in said


async def test_a_draft_whose_person_version_adds_a_short_food_stays_a_draft(
    house: RealDb,
) -> None:
    recipe_id = await _draft()
    db = service.Db(OWNER)
    flour = await _plain_food("Flour")
    await service.set_recipe_variant(
        db,
        household_id=HOUSEHOLD_ID,
        recipe_id=recipe_id,
        user_id=OWNER_ID,
        action="add",
        food_id=flour,
        amount=50,
        unit="g",
    )
    leek = _food_of(house, recipe_id, "Leek")
    house.execute(
        "update public.foods set calories = 61, protein_g = 1.5, carbs_g = 14, "
        "fat_g = 0.3, nutrition_source = 'manual' where id = %s",
        (leek,),
    )
    set_strict_macros(house, True)
    saved, problems = await _save(recipe_id)
    assert not saved
    assert _codes(problems) == ["ingredient_no_macros"]
    assert "Flour" in problems[0].message


async def test_a_draft_check_with_the_flag_off_reads_no_foods_and_no_versions(
    house: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    set_strict_macros(house, False)
    recipe_id = await _draft()

    async def never(*_a: Any, **_k: Any) -> Any:
        raise AssertionError("the flag is off: no extra read")

    monkeypatch.setattr(foods_service, "effective_foods_by_ids", never)
    monkeypatch.setattr(service.Db, "list_overrides", never)
    assert (await _save(recipe_id))[0]
    flags.CACHE.invalidate()


# ---- what a draft shows is what Save would answer now


async def _read_draft(recipe_id: str) -> tuple[list[str], bool]:
    """The problem codes ``get_recipe`` lists for a draft, and whether it calls it
    ready to save."""
    got = await call_tool(OWNER, "get_recipe", {"id": recipe_id})
    assert not failed(got), tool_text(got)
    out = got["structuredContent"]
    return [p["code"] for p in out["problems"]], out["ready_to_save"]


async def test_get_recipe_shows_a_draft_s_problems_as_they_stand_now_not_as_recorded(
    house: RealDb,
) -> None:
    set_strict_macros(house, True)
    recipe_id = await _draft()
    assert await _read_draft(recipe_id) == (["ingredient_no_macros"], False)
    # The food gets its numbers outside the recipe: nothing rechecks the draft.
    leek = _food_of(house, recipe_id, "Leek")
    typed = await _rest(house, "PATCH", f"/api/v1/foods/foods/{leek}", FOUR_MACROS)
    assert typed.status_code == 200, typed.text
    assert await _read_draft(recipe_id) == ([], True)
    assert (await _save(recipe_id)) == (True, [])


async def test_get_recipe_follows_the_flag_for_a_draft_both_ways(
    house: RealDb,
) -> None:
    set_strict_macros(house, False)
    recipe_id = await _draft()
    assert await _read_draft(recipe_id) == ([], True)
    set_strict_macros(house, True)
    assert await _read_draft(recipe_id) == (["ingredient_no_macros"], False)
    assert not (await _save(recipe_id))[0]
    set_strict_macros(house, False)
    assert await _read_draft(recipe_id) == ([], True)
    assert (await _save(recipe_id))[0]


async def test_get_recipe_text_lists_what_save_would_refuse_for_only_while_the_flag_is_on(
    house: RealDb,
) -> None:
    set_strict_macros(house, True)
    recipe_id = await _draft()
    got = await call_tool(OWNER, "get_recipe", {"id": recipe_id})
    assert "needs its" in tool_text(got)
    assert "ready to save" not in tool_text(got)
    # Recorded while the flag was on; the flag is off now.
    set_strict_macros(house, False)
    got = await call_tool(OWNER, "get_recipe", {"id": recipe_id})
    assert "needs its" not in tool_text(got)
    assert "it passes the check and is ready to save" in tool_text(got)


async def test_a_draft_read_with_the_flag_off_reads_the_foods_and_versions_it_always_did(
    house: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Showing the check's answer on read costs no food or version read while the
    flag is off: the page's own one of each, and with the flag on one more."""
    recipe_id = await _draft()
    calls: list[str] = []
    wrapped_foods = foods_service.effective_foods_by_ids
    wrapped_overrides = service.Db.list_overrides

    async def foods_read(*args: Any, **kwargs: Any) -> Any:
        calls.append("foods")
        return await wrapped_foods(*args, **kwargs)

    async def overrides_read(self: Any, *args: Any, **kwargs: Any) -> Any:
        calls.append("versions")
        return await wrapped_overrides(self, *args, **kwargs)

    monkeypatch.setattr(foods_service, "effective_foods_by_ids", foods_read)
    monkeypatch.setattr(service.Db, "list_overrides", overrides_read)
    set_strict_macros(house, False)
    await _read_draft(recipe_id)
    assert sorted(calls) == ["foods", "versions"]
    calls.clear()
    set_strict_macros(house, True)
    await _read_draft(recipe_id)
    assert sorted(calls) == ["foods", "foods", "versions", "versions"]


async def test_a_draft_read_with_the_flag_off_shows_what_it_recorded(
    house: RealDb,
) -> None:
    """With the flag off nothing new is worked out for a draft that has its record: it
    shows what it recorded (a draft's other problems depend on the recipe alone)."""
    set_strict_macros(house, False)
    recipe_id = await _draft()
    house.execute(
        "update public.recipe_imports set problems = %s::jsonb where recipe_id = %s",
        (
            json.dumps(
                [
                    {
                        "code": "no_instructions",
                        "message": "Add the steps.",
                        "ingredient_id": None,
                        "line": None,
                    }
                ]
            ),
            recipe_id,
        ),
    )
    assert await _read_draft(recipe_id) == (["no_instructions"], False)
    set_strict_macros(house, True)
    assert await _read_draft(recipe_id) == (["ingredient_no_macros"], False)


async def test_a_draft_a_share_made_is_checked_when_read_even_with_the_flag_off(
    house: RealDb,
) -> None:
    set_strict_macros(house, True)
    result = await _receive(_draft_shared_doc(_shared_line("Leeks"), steps=None))
    set_strict_macros(house, False)
    assert await _read_draft(result.recipe.id) == (["no_instructions"], False)
    assert not (await _save(result.recipe.id))[0]


async def test_a_saved_recipe_reads_no_macro_problem_with_the_flag_on(
    kitchen: RealDb,
) -> None:
    recipe_id = await _saved_with_a_short_food(kitchen)
    kitchen.execute(
        "insert into public.recipe_imports"
        " (recipe_id, household_id, source_kind, source_text, source_text_origin,"
        " problems) values (%s, %s, 'text', 'Omelette', 'pasted', %s::jsonb)",
        (
            recipe_id,
            HOUSEHOLD_ID,
            json.dumps(
                [
                    {
                        "code": "no_name",
                        "message": "Add a recipe name.",
                        "ingredient_id": None,
                        "line": None,
                    }
                ]
            ),
        ),
    )
    got = await call_tool(OWNER, "get_recipe", {"id": recipe_id})
    assert not failed(got), tool_text(got)
    # What it recorded, as always (the recipe has a name, so the check would not
    # say it); Flour has no numbers and is not named.
    assert [p["code"] for p in got["structuredContent"]["problems"]] == ["no_name"]


async def test_the_recipe_rows_of_a_draft_carry_the_problems_as_they_stand_now(
    house: RealDb,
) -> None:
    set_strict_macros(house, True)
    recipe_id = await _draft()

    async def recorded() -> list[str]:
        rows = await _rest(
            house, "GET", f"/api/v1/recipes/recipe-rows?recipe_id={recipe_id}"
        )
        assert rows.status_code == 200, rows.text
        return [p["code"] for p in rows.json()["imports"][0]["problems"]]

    assert await recorded() == ["ingredient_no_macros"]
    leek = _food_of(house, recipe_id, "Leek")
    typed = await _rest(house, "PATCH", f"/api/v1/foods/foods/{leek}", FOUR_MACROS)
    assert typed.status_code == 200, typed.text
    assert await recorded() == []


# ---- a saved recipe is never refused over it


async def _saved_with_a_short_food(real: RealDb) -> str:
    """The kitchen's omelette, then Flour (it has no numbers) added as a measured line,
    and the foods stocked, before the flag is on."""
    set_strict_macros(real, False)
    recipe = await omelette(real)
    added = await _rest(
        real,
        "POST",
        f"/api/v1/recipes/recipes/{recipe['id']}/ingredients",
        {"food_id": FLOUR, "amount": 100, "unit": "g"},
    )
    assert added.status_code == 201, added.text
    for food_id, amount, unit in (
        (EGGS, 6, "each"),
        (MILK, 500, "ml"),
        (FLOUR, 500, "g"),
    ):
        stocked = await _rest(
            real,
            "POST",
            "/api/v1/kitchen/fridge-items",
            {
                "location_id": FRIDGE,
                "kind": "food",
                "food_id": food_id,
                "amount": amount,
                "unit": unit,
            },
        )
        assert stocked.status_code == 201, stocked.text
    set_strict_macros(real, True)
    return str(recipe["id"])


async def test_a_saved_recipe_with_a_short_food_verifies_with_the_flag_on(
    kitchen: RealDb,
) -> None:
    recipe_id = await _saved_with_a_short_food(kitchen)
    problems, verification = await service.recheck_recipe(
        service.Db(OWNER), HOUSEHOLD_ID, recipe_id
    )
    assert verification == "verified"
    assert "ingredient_no_macros" not in _codes(problems)


async def test_a_saved_recipe_with_a_short_food_takes_an_edit_and_an_undo_state(
    kitchen: RealDb,
) -> None:
    from foodable_api.core.db import run

    recipe_id = await _saved_with_a_short_food(kitchen)
    db = service.Db(OWNER)
    edited = await service.update_recipe(
        db, HOUSEHOLD_ID, recipe_id, instructions="1. Whisk\n2. Fry"
    )
    assert edited is not None
    async with run(OWNER) as tx:
        state = await service.recipe_check_state(tx, HOUSEHOLD_ID, recipe_id)
    assert state is not None
    assert state.problems == ()


async def test_a_saved_recipe_with_a_short_food_cooks_logs_and_goes_on_the_list(
    kitchen: RealDb,
) -> None:
    recipe_id = await _saved_with_a_short_food(kitchen)
    base = f"/api/v1/recipes/recipes/{recipe_id}"
    listed = await _rest(
        kitchen, "POST", f"{base}/grocery", {"store_id": STORE, "total_portions": 6}
    )
    assert listed.status_code == 200, listed.text
    logged = await _rest(
        kitchen,
        "POST",
        f"{base}/log",
        {
            "date": today(),
            "meal_type": "dinner",
            "people": [{"member_id": OWNER_ID, "portions": 1}],
        },
    )
    assert logged.status_code == 201, logged.text
    cooked = await _rest(kitchen, "POST", f"{base}/cook", {"total_portions": 1})
    assert cooked.status_code == 200, cooked.text


# ---- what a share writes for each food

DRAFT_SHARE_HH = "11111111-1111-4111-8111-111111111111"
DRAFT_FOOD = "22222222-2222-4222-8222-222222222222"
USUAL = "33333333-3333-4333-8333-333333333333"
PRODUCT = "44444444-4444-4444-8444-444444444444"


def _food(**over: Any) -> Food:
    base = Food(
        id=DRAFT_FOOD,
        household_id=DRAFT_SHARE_HH,
        kind="food",
        name="Red lentils",
        normalized_name="red lentils",
        nutrition_basis="100g",
        grams_per_each=40,
        calories=352,
        protein_g=24.6,
        carbs_g=63,
        fat_g=1.1,
        nutrition_source="manual",
    )
    return dataclasses.replace(base, **over)


def _product(food_id: str, **over: Any) -> Food:
    return _food(
        id=food_id, generic_food_id=DRAFT_FOOD, nutrition_source="manual", **over
    )


def _block(food: Food, *others: Food) -> dict[str, Any]:
    catalog = {f.id: f for f in (food, *others)}
    eff = foods_service.effective_food(food, catalog)
    line = service.Ingredient(
        id="line",
        household_id=DRAFT_SHARE_HH,
        recipe_id="r",
        display_name="Red lentils",
        quantity=service.Quantity(300, "g"),
        food_id=food.id,
        sort_order=0,
        note=None,
    )
    doc = service.recipe_share_document(
        _draft_recipe(household_id=DRAFT_SHARE_HH, verification="verified"),
        [line],
        {food.id: food},
        effective={food.id: eff},
    )
    assert doc is not None
    return doc["ingredients"][0]["food"]


def test_a_food_with_numbers_typed_on_it_is_shared_as_its_own() -> None:
    block = _block(_food())
    assert (block["calories"], block["grams_per_each"]) == (352, 40)
    assert "own_numbers" not in block
    assert "quick_logged" not in block


def test_a_food_reading_its_usual_product_is_shared_with_the_product_s_numbers_not_as_its_own() -> (
    None
):
    plain = _food(calories=999, usual_product_id=USUAL)
    usual = _product(USUAL, calories=61, protein_g=1.5, carbs_g=14, fat_g=0.3)
    block = _block(plain, usual)
    assert (block["calories"], block["carbs_g"]) == (61, 14)
    assert block["own_numbers"] is False


def test_a_food_with_custom_numbers_under_a_usual_that_gives_the_numbers_is_not_own() -> (
    None
):
    plain = _food(usual_product_id=USUAL)
    usual = _product(USUAL, calories=61, protein_g=1.5, carbs_g=14, fat_g=0.3)
    assert foods_service.has_custom_numbers(plain)
    block = _block(plain, usual)
    assert block["calories"] == 61
    assert block["own_numbers"] is False


def test_a_food_held_by_a_fallback_is_shared_with_its_numbers_and_not_as_its_own() -> (
    None
):
    none = dict(
        calories=None, protein_g=None, carbs_g=None, fat_g=None, nutrition_source=None
    )
    plain = _food(fallback_product_id=PRODUCT, **none)
    product = _product(PRODUCT, calories=130, protein_g=3, carbs_g=28, fat_g=0.3)
    block = _block(plain, product)
    assert (block["calories"], block["fat_g"]) == (130, 0.3)
    assert block["own_numbers"] is False


def test_a_food_with_numbers_from_open_food_facts_is_not_shared_as_its_own() -> None:
    plain = _food(nutrition_source="openfoodfacts", off_source_id="3017620422003")
    assert _block(plain)["own_numbers"] is False


def test_a_product_with_numbers_typed_on_it_is_shared_as_typed() -> None:
    block = _block(_product(PRODUCT, calories=61, protein_g=1.5, carbs_g=14, fat_g=0.3))
    assert block["calories"] == 61
    assert "own_numbers" not in block


def test_a_food_with_one_to_three_typed_macros_is_shared_as_typed() -> None:
    one = dict(protein_g=None, carbs_g=None, fat_g=None)
    block = _block(_food(**one))
    assert (block["calories"], block["protein_g"]) == (352, None)
    assert "own_numbers" not in block


@pytest.mark.parametrize(
    "numbers",
    [{}, dict(protein_g=None, carbs_g=None, fat_g=None)],
    ids=["four macros", "one macro"],
)
def test_a_food_with_open_food_facts_numbers_on_its_own_row_is_not_shared_as_its_own(
    numbers: dict[str, Any],
) -> None:
    scanned = dataclasses.replace(
        _product(PRODUCT, **numbers),
        nutrition_source="openfoodfacts",
        off_source_id="3017620422003",
    )
    assert _block(scanned)["own_numbers"] is False


def test_a_quick_logged_food_reading_its_usual_product_s_numbers_is_shared_without_the_mark() -> (
    None
):
    plain = _food(quick_logged=True, usual_product_id=USUAL)
    usual = _product(USUAL, calories=61, protein_g=1.5, carbs_g=14, fat_g=0.3)
    block = _block(plain, usual)
    assert block["calories"] == 61
    assert block["own_numbers"] is False
    assert "quick_logged" not in block


def test_a_quick_logged_food_held_by_a_fallback_is_shared_without_the_mark() -> None:
    none = dict(
        calories=None, protein_g=None, carbs_g=None, fat_g=None, nutrition_source=None
    )
    plain = _food(quick_logged=True, fallback_product_id=PRODUCT, **none)
    product = _product(PRODUCT, calories=130, protein_g=3, carbs_g=28, fat_g=0.3)
    block = _block(plain, product)
    assert block["calories"] == 130
    assert "quick_logged" not in block


async def test_numbers_a_product_or_a_partial_food_had_typed_arrive_typed(
    house: RealDb,
) -> None:
    product = _block(
        _product(PRODUCT, calories=61, protein_g=1.5, carbs_g=14, fat_g=0.3)
    )
    partial = _block(_food(protein_g=None, carbs_g=None, fat_g=None))
    await _receive(
        _draft_shared_doc(
            _shared_line("Leek bunch", **product),
            _shared_line("Dry pasta", **partial),
        )
    )
    assert _draft_row(house, "Leek bunch")[:2] == ("manual", None)
    assert _draft_row(house, "Dry pasta")[:2] == ("manual", None)


def test_a_food_with_no_numbers_at_all_is_written_empty_and_says_nothing_about_them() -> (
    None
):
    empty = dict(
        calories=None, protein_g=None, carbs_g=None, fat_g=None, nutrition_source=None
    )
    block = _block(_food(**empty))
    assert (block["calories"], block["protein_g"], block["carbs_g"]) == (None,) * 3
    assert "own_numbers" not in block


def test_a_quick_logged_food_s_mark_travels_with_its_numbers() -> None:
    block = _block(_food(quick_logged=True))
    assert block["quick_logged"] is True
    assert "own_numbers" not in block


def test_the_factors_are_written_in_the_order_the_food_reads_them() -> None:
    plain = _food(usual_product_id=USUAL, grams_per_each=10, grams_per_ml=None)
    usual = _product(USUAL, calories=61, protein_g=1.5, carbs_g=14, fat_g=0.3)
    usual = dataclasses.replace(usual, grams_per_each=25, grams_per_ml=1.1)
    block = _block(plain, usual)
    eff = foods_service.effective_food(plain, {plain.id: plain, usual.id: usual})
    assert (block["grams_per_each"], block["grams_per_ml"]) == (
        eff.food.grams_per_each,
        eff.food.grams_per_ml,
    )
    assert (block["grams_per_each"], block["grams_per_ml"]) == (25, 1.1)


# ---- what the reader accepts


_NULLS = dict.fromkeys(
    ["calories", "protein_g", "carbs_g", "fat_g", "fiber_g", "sugar_g",
     "saturated_fat_g", "alcohol_g", "caffeine_mg", "grams_per_ml", "grams_per_each"]
)  # fmt: skip


def _document(food: dict[str, Any]) -> dict[str, Any]:
    food = {**_NULLS, **food}
    return {
        "version": service.SHARE_DOCUMENT_VERSION,
        "name": "Lentil soup",
        "portions": 4,
        "instructions": STEPS,
        "tags": [],
        "ingredients": [
            {"food_name": "Red lentils", "amount": 300, "unit": "g", "food": food}
        ],
    }


@pytest.mark.parametrize("key", ["own_numbers", "quick_logged"])
@pytest.mark.parametrize("value", ["false", 0, 1, None, [], {}])
def test_a_document_whose_flag_is_not_a_boolean_is_refused_at_its_path(
    key: str, value: Any
) -> None:
    with pytest.raises(service.ShareDocumentError) as refused:
        service.validate_share_document(_document({"calories": 1, key: value}))
    assert f"ingredients.0.food.{key}: " in str(refused.value)
    assert "expected boolean" in str(refused.value)


def test_a_document_without_the_flags_is_read_as_it_always_was() -> None:
    doc = service.validate_share_document(_document({"calories": 1}))
    food = doc["ingredients"][0]["food"]
    assert "own_numbers" not in food
    assert "quick_logged" not in food


def test_a_document_with_the_flags_is_read_and_keeps_them() -> None:
    doc = service.validate_share_document(
        _document({"calories": 1, "own_numbers": False, "quick_logged": True})
    )
    food = doc["ingredients"][0]["food"]
    assert (food["own_numbers"], food["quick_logged"]) == (False, True)


# ---- the receiver


def _shared_line(
    name: str, amount: float | None = 100, unit: str | None = "g", **food: Any
) -> dict[str, Any]:
    return {
        "food_name": name,
        "amount": amount,
        "unit": unit,
        "food": {**_NULLS, **food},
    }


def _draft_shared_doc(
    *lines: dict[str, Any], steps: str | None = STEPS
) -> dict[str, Any]:
    return service.validate_share_document(
        {
            "version": service.SHARE_DOCUMENT_VERSION,
            "name": "Lentil soup",
            "portions": 4,
            "instructions": steps,
            "tags": [],
            "ingredients": list(lines),
        }
    )


async def _receive(doc: dict[str, Any]) -> service.SharedImportResult:
    from foodable_api.core.db import run

    async with run(OWNER) as tx:
        return await service.import_shared_document(tx, HOUSEHOLD_ID, OWNER_ID, doc)


def _draft_row(real: RealDb, name: str) -> tuple[Any, ...]:
    return real.rows(
        "select nutrition_source, off_source_id, quick_logged, calories::float8, "
        "protein_g::float8, nutrition_basis from public.foods "
        "where household_id = %s and name = %s",
        (HOUSEHOLD_ID, name),
    )[0]


RICE: dict[str, Any] = dict(calories=130, protein_g=2.7, carbs_g=28, fat_g=0.3)


def _id_of(real: RealDb, name: str) -> str:
    return str(
        real.scalar(
            "select id from public.foods where household_id = %s and name = %s",
            (HOUSEHOLD_ID, name),
        )
    )


async def _reads(food_id: str) -> foods_service.EffectiveFood:
    from foodable_api.core.db import run
    from foodable_api.domains.foods.repository import FoodsStore

    async with run(OWNER) as tx:
        found = await foods_service.effective_foods_by_ids(
            FoodsStore(tx), HOUSEHOLD_ID, [food_id]
        )
    return found[food_id]


async def test_numbers_that_were_not_the_senders_own_arrive_as_open_food_facts_ones_with_no_code(
    house: RealDb,
) -> None:
    await _receive(
        _draft_shared_doc(
            _shared_line("Rice", own_numbers=False, **RICE),
            _shared_line("Lentils", **RICE),
        )
    )
    assert _draft_row(house, "Rice")[:2] == ("openfoodfacts", None)
    assert _draft_row(house, "Lentils")[:2] == ("manual", None)
    rice = await _reads(_id_of(house, "Rice"))
    lentils = await _reads(_id_of(house, "Lentils"))
    assert not foods_service.has_custom_numbers(rice.food)
    assert rice.food.calories == 130
    assert (lentils.source, lentils.food.calories) == ("custom", 130)


async def test_a_quick_log_s_mark_is_kept_on_the_receivers_copy(house: RealDb) -> None:
    await _receive(
        _draft_shared_doc(
            _shared_line("Lunch bowl", 1, "each", quick_logged=True, **RICE),
            _shared_line("Plain rice", **RICE),
        )
    )
    assert _draft_row(house, "Lunch bowl")[2] is True
    assert _draft_row(house, "Plain rice")[2] is False


async def test_a_shared_quick_log_reads_per_serving_for_the_receiver_and_its_weight_is_a_gap(
    house: RealDb,
) -> None:
    """The receiver's copy keeps the mark with the numbers, so a line of it in each
    counts them and a line in grams is the gap every quick log has. The weight the
    sender typed on it is the receiver's to read only once the mark is gone."""
    await _receive(
        _draft_shared_doc(
            _shared_line(
                "Lunch bowl",
                2,
                "each",
                quick_logged=True,
                grams_per_each=340,
                **RICE,
            ),
        )
    )
    bowl = _id_of(house, "Lunch bowl")
    read = await _reads(bowl)
    assert read.food.quick_logged is True
    lines = _lines((bowl, 2, "each"), (bowl, 300, "g"))
    catalog = {bowl: read}
    assert service.ingredient_gaps(lines[0], read) == []
    assert [g.reason for g in service.ingredient_gaps(lines[1], read)] == [
        "no_nutrition"
    ]
    macros = service.macros_for_person(lines, 1, 1, catalog)
    assert (macros["calories"], macros["incomplete"]) == (260, True)
    # Typing a macro on the receiver's copy ends the mark: the sender's weight counts.
    house.execute("update public.foods set quick_logged = false where id = %s", (bowl,))
    freed = await _reads(bowl)
    assert service.ingredient_gaps(lines[1], freed) == []
    assert service.macros_for_person(lines[1:], 1, 1, {bowl: freed})["calories"] == 390


async def test_a_food_the_receiver_already_has_is_matched_and_never_changed(
    house: RealDb,
) -> None:
    mine = await _food_with_numbers(house, "Rice")
    before = house.rows("select * from public.foods where id = %s", (mine,))
    result = await _receive(
        _draft_shared_doc(
            _shared_line("Rice", own_numbers=False, quick_logged=True, **RICE),
        )
    )
    assert [line.status for line in result.ingredients] == ["matched"]
    assert house.rows("select * from public.foods where id = %s", (mine,)) == before


async def test_a_product_the_receiver_buys_later_comes_before_the_borrowed_numbers(
    house: RealDb,
) -> None:
    from foodable_api.core.db import run
    from foodable_api.domains.foods.repository import FoodsStore

    await _receive(_draft_shared_doc(_shared_line("Rice", own_numbers=False, **RICE)))
    rice = _id_of(house, "Rice")
    assert (await _reads(rice)).source == "own"
    product = "00000000-0000-4000-8000-0f0000000002"
    house.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "generic_food_id, calories, protein_g, carbs_g, fat_g, nutrition_source) "
        "values (%s, %s, 'food', 'Basmati', 'basmati', %s, 350, 8, 77, 1, 'manual')",
        (product, HOUSEHOLD_ID, rice),
    )
    async with run(OWNER) as tx:
        await foods_service.refresh_fallback(FoodsStore(tx), HOUSEHOLD_ID, [rice])
    bought = await _reads(rice)
    assert (bought.source, bought.food.calories) == ("fallback", 350)
    house.execute(
        "update public.foods set usual_product_id = %s where id = %s", (product, rice)
    )
    usual = await _reads(rice)
    assert (usual.source, usual.food.calories) == ("usual", 350)
    assert _draft_row(house, "Rice")[3] == 130  # the borrowed numbers stay on the row


async def test_typed_numbers_beat_a_product_the_receiver_buys_later(
    house: RealDb,
) -> None:
    await _receive(_draft_shared_doc(_shared_line("Rice", **RICE)))
    rice = _id_of(house, "Rice")
    house.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "generic_food_id, calories, protein_g, carbs_g, fat_g, nutrition_source) "
        "values (%s, %s, 'food', 'Basmati', 'basmati', %s, 350, 8, 77, 1, 'manual')",
        ("00000000-0000-4000-8000-0f0000000002", HOUSEHOLD_ID, rice),
    )
    assert (await _reads(rice)).source == "custom"


async def test_borrowed_numbers_arrive_on_the_basis_they_have_and_typed_ones_on_none(
    house: RealDb,
) -> None:
    await _receive(
        _draft_shared_doc(
            _shared_line("Rice", own_numbers=False, **RICE),
            _shared_line("Milk", own_numbers=False, nutrition_basis="100ml", **RICE),
            _shared_line("Lentils", **RICE),
        )
    )
    assert _draft_row(house, "Rice")[5] == "100g"
    assert _draft_row(house, "Milk")[5] == "100ml"
    assert _draft_row(house, "Lentils")[5] is None


MILK_SCAN: dict[str, Any] = {
    "name": "Milk",
    "nutrition_basis": "100ml",
    "per_100": {
        "calories": 64,
        "protein_g": 3.3,
        "carbs_g": 4.8,
        "fat_g": 3.6,
        "fiber_g": 0.0,
        "sugar_g": 4.8,
        "saturated_fat_g": 2.3,
        "alcohol_g": None,
    },
}


@pytest.mark.parametrize("borrowed", [False, True], ids=["typed", "borrowed"])
async def test_a_scan_that_lands_on_a_received_food_by_name_leaves_its_numbers_as_they_were(
    house: RealDb, borrowed: bool
) -> None:
    from foodable_api.core.db import run

    numbers: dict[str, Any] = dict(calories=61, protein_g=3.2, carbs_g=4.7, fat_g=3.3)
    if borrowed:
        numbers["own_numbers"] = False
    await _receive(_draft_shared_doc(_shared_line("Milk", **numbers)))
    columns = (
        "select nutrition_source, nutrition_basis, calories::float8, "
        "sugar_g::float8, fiber_g::float8, saturated_fat_g::float8 "
        "from public.foods where household_id = %s and name = 'Milk'"
    )
    before = house.rows(columns, (HOUSEHOLD_ID,))[0]
    async with run(OWNER) as tx:
        await foods_service.find_or_create_food_by_barcode_from_hit(
            FoodsStore(tx), HOUSEHOLD_ID, "0000000000017", MILK_SCAN
        )
    after = house.rows(columns, (HOUSEHOLD_ID,))[0]
    # Per 100 g numbers are never relabelled per 100 ml, and nothing is filled from
    # a product that is per 100 ml.
    assert after == before
    assert after[1] == ("100g" if borrowed else None)


async def test_a_scan_on_the_same_basis_still_fills_what_a_borrowed_food_lacks(
    house: RealDb,
) -> None:
    from foodable_api.core.db import run

    await _receive(_draft_shared_doc(_shared_line("Milk", own_numbers=False, **RICE)))
    per_100g = {**MILK_SCAN, "nutrition_basis": "100g"}
    async with run(OWNER) as tx:
        await foods_service.find_or_create_food_by_barcode_from_hit(
            FoodsStore(tx), HOUSEHOLD_ID, "0000000000017", per_100g
        )
    assert house.rows(
        "select nutrition_basis, calories::float8, sugar_g::float8 "
        "from public.foods where household_id = %s and name = 'Milk'",
        (HOUSEHOLD_ID,),
    )[0] == ("100g", 130, 4.8)


# ---- a shared recipe whose measured line is still short


def _flag_on(real: RealDb, name: str) -> None:
    real.execute(
        "insert into public.feature_flag_values (household_id, name, value) "
        "values (%s, %s, 'true'::jsonb) on conflict (household_id, name) "
        "do update set value = excluded.value",
        (HOUSEHOLD_ID, name),
    )
    flags.CACHE.invalidate()


def _verification(real: RealDb, recipe_id: str) -> tuple[Any, ...]:
    return real.rows(
        "select verification, draft_expires_at - now() > interval '6 days 23 hours', "
        "draft_expires_at - now() < interval '7 days 1 hour' "
        "from public.recipes where id = %s",
        (recipe_id,),
    )[0]


@pytest.mark.parametrize(
    ("strict", "line", "arrives"),
    [
        (True, _shared_line("Leeks"), "unverified"),
        (True, _shared_line("Leeks", None, None), "verified"),
        (True, _shared_line("Leeks", **RICE), "verified"),
        (True, _shared_line("Leeks", calories=61), "unverified"),
        (False, _shared_line("Leeks"), "verified"),
    ],
    ids=[
        "flag on, measured line with no numbers",
        "flag on, to-taste line with no numbers",
        "flag on, every number there",
        "flag on, one macro of four",
        "flag off, measured line with no numbers",
    ],
)
async def test_a_shared_recipe_arrives_as_a_draft_only_when_a_measured_line_is_still_short_with_the_flag_on(
    house: RealDb, strict: bool, line: dict[str, Any], arrives: str
) -> None:
    set_strict_macros(house, strict)
    result = await _receive(_draft_shared_doc(line))
    row = _verification(house, result.recipe.id)
    assert row[0] == arrives
    assert result.recipe.verification == arrives
    if arrives == "unverified":
        assert row[1:] == (True, True)  # seven days
    else:
        assert result.recipe.draft_expires_at is None


async def test_a_shared_recipe_matching_a_household_food_without_numbers_is_a_draft(
    house: RealDb,
) -> None:
    mine = await _plain_food("Leeks")
    set_strict_macros(house, True)
    result = await _receive(_draft_shared_doc(_shared_line("Leeks", **RICE)))
    assert result.recipe.verification == "unverified"
    assert [(line.status, line.food_id) for line in result.ingredients] == [
        ("matched", mine)
    ]


async def test_the_draft_a_share_makes_names_the_line_and_saves_once_it_has_numbers(
    house: RealDb,
) -> None:
    set_strict_macros(house, True)
    result = await _receive(
        _draft_shared_doc(_shared_line("Rice", **RICE), _shared_line("Leeks"))
    )
    recipe_id = result.recipe.id
    got = await _rest(house, "GET", f"/api/v1/recipes/recipes/{recipe_id}")
    assert got.status_code == 200, got.text
    saved, problems = await _save(recipe_id)
    assert not saved
    assert [(p.code, "Leeks" in p.message) for p in problems] == [
        ("ingredient_no_macros", True)
    ]
    typed = await _rest(
        house, "PATCH", f"/api/v1/foods/foods/{_id_of(house, 'Leeks')}", FOUR_MACROS
    )
    assert typed.status_code == 200, typed.text
    assert (await _save(recipe_id)) == (True, [])
    assert house.scalar(
        "select verification from public.recipes where id = %s", (recipe_id,)
    ) == ("verified")


async def test_a_draft_from_a_share_is_a_draft_to_everything_that_treats_one_differently(
    house: RealDb,
) -> None:
    set_strict_macros(house, True)
    result = await _receive(_draft_shared_doc(_shared_line("Leeks")))
    base = f"/api/v1/recipes/recipes/{result.recipe.id}"
    listed = await _rest(house, "GET", "/api/v1/recipes/recipes")
    assert result.recipe.id not in [r["id"] for r in listed.json()["recipes"]]
    drafts = await _rest(
        house, "GET", "/api/v1/recipes/recipes?verification=unverified"
    )
    assert result.recipe.id in [r["id"] for r in drafts.json()["recipes"]]
    cooked = await _rest(house, "POST", f"{base}/cook", {"total_portions": 1})
    assert cooked.status_code == 422, cooked.text
    assert cooked.json()["detail"] == service.RECIPE_DRAFT_REFUSAL
    _flag_on(house, "mcp-share-links")
    shared = await _rest(
        house,
        "POST",
        "/api/v1/recipes/share-links",
        {"kind": "recipe", "recipe_id": result.recipe.id},
    )
    assert shared.status_code == 422, shared.text
    assert shared.json()["detail"] == service.RECIPE_DRAFT_REFUSAL


def _imports_of(real: RealDb, recipe_id: str) -> Any:
    return real.scalar(
        "select count(*) from public.recipe_imports where recipe_id = %s", (recipe_id,)
    )


async def test_a_draft_a_share_makes_has_no_import_row_and_reads_like_any_draft(
    house: RealDb,
) -> None:
    set_strict_macros(house, True)
    result = await _receive(
        _draft_shared_doc(_shared_line("Rice", **RICE), _shared_line("Leeks"))
    )
    recipe_id = result.recipe.id
    assert _imports_of(house, recipe_id) == 0
    got = await call_tool(OWNER, "get_recipe", {"id": recipe_id})
    assert not failed(got), tool_text(got)
    assert "Import:" not in tool_text(got)
    out = got["structuredContent"]
    assert out["import"] is None
    assert [p["code"] for p in out["problems"]] == ["ingredient_no_macros"]
    assert out["ready_to_save"] is False
    checked = await call_tool(OWNER, "verify_recipe", {"recipe_id": recipe_id})
    assert [p["code"] for p in checked["structuredContent"]["problems"]] == [
        "ingredient_no_macros"
    ]
    assert not (await _save(recipe_id))[0]
    typed = await _rest(
        house, "PATCH", f"/api/v1/foods/foods/{_id_of(house, 'Leeks')}", FOUR_MACROS
    )
    assert typed.status_code == 200, typed.text
    assert (await _save(recipe_id)) == (True, [])
    saved = await call_tool(OWNER, "get_recipe", {"id": recipe_id})
    assert "Import:" not in tool_text(saved)
    assert _imports_of(house, recipe_id) == 0


async def test_a_draft_a_share_makes_is_discarded_brought_back_and_swept_like_any_draft(
    house: RealDb,
) -> None:
    from foodable_api.core.guard import undo_agent_action
    from foodable_api.domains.recipes import jobs

    house.execute("update public.household_members set agents_can_delete = true")
    set_strict_macros(house, True)
    first = await _receive(_draft_shared_doc(_shared_line("Leeks")))
    discarded = await call_tool(
        OWNER, "discard_recipe_draft", {"recipe_id": first.recipe.id}
    )
    assert not failed(discarded), tool_text(discarded)
    assert house.scalar("select count(*) from public.recipes") == 0
    action = house.scalar(
        "select id::text from public.agent_actions where tool = 'discard_recipe_draft'"
    )
    undone = await undo_agent_action(HOUSEHOLD_ID, OWNER_ID, str(action))
    assert undone.status == "undone", undone.message
    assert _verification(house, first.recipe.id)[0] == "unverified"
    assert _imports_of(house, first.recipe.id) == 0
    house.execute(
        "update public.recipes set draft_expires_at = now() - interval '1 day' "
        "where id = %s",
        (first.recipe.id,),
    )
    assert await jobs.sweep_expired_drafts() == 1
    assert house.scalar("select count(*) from public.recipes") == 0


async def test_the_answer_to_a_shared_import_says_it_is_a_draft_with_its_expiry(
    house: RealDb,
) -> None:
    set_strict_macros(house, True)
    _flag_on(house, "mcp-share-links")
    doc = _draft_shared_doc(_shared_line("Leeks"))
    answer = await _rest(
        house,
        "POST",
        "/api/v1/recipes/imports/shared",
        {"document": json.dumps(doc)},
    )
    assert answer.status_code == 201, answer.text
    recipe = answer.json()["recipe"]
    assert recipe["verification"] == "unverified"
    assert recipe["draft_expires_at"] is not None


# ---- what an agent is told


async def test_the_agent_is_told_a_shared_recipe_arrived_as_a_draft_and_why(
    house: RealDb,
) -> None:
    set_strict_macros(house, True)
    result = await call_tool(
        OWNER,
        "import_shared_recipe",
        {"document": json.dumps(_draft_shared_doc(_shared_line("Leeks")))},
    )
    assert not failed(result), tool_text(result)
    said = tool_text(result)
    assert "arrived as a draft" in said
    assert "Leeks needs its calories, protein, carbs and fat" in said
    assert "some of its foods still need numbers: Leeks needs its" in said
    assert "have no numbers" not in said
    assert "Give those foods" not in said
    assert result["structuredContent"]["status"] == "imported"


async def test_the_agent_is_told_nothing_of_a_draft_when_the_recipe_arrives_saved(
    house: RealDb,
) -> None:
    set_strict_macros(house, False)
    result = await call_tool(
        OWNER,
        "import_shared_recipe",
        {"document": json.dumps(_draft_shared_doc(_shared_line("Leeks")))},
    )
    assert not failed(result), tool_text(result)
    assert "draft" not in tool_text(result)


async def _share_twice(house: RealDb, strict: bool, **second: Any) -> dict[str, Any]:
    """Share a recipe called Lentil soup, then the same name again, and answer the
    second: the household already has the first, so the second is renamed."""
    set_strict_macros(house, strict)
    first = await call_tool(
        OWNER,
        "import_shared_recipe",
        {"document": json.dumps(_draft_shared_doc(_shared_line("Rice", **RICE)))},
    )
    assert not failed(first), tool_text(first)
    answered = await call_tool(
        OWNER,
        "import_shared_recipe",
        {
            "document": json.dumps(
                _draft_shared_doc(*second["lines"], **second.get("doc", {}))
            )
        },
    )
    assert not failed(answered), tool_text(answered)
    return answered


async def test_a_renamed_share_that_arrives_as_a_draft_is_not_said_to_be_saved(
    house: RealDb,
) -> None:
    answered = await _share_twice(house, True, lines=[_shared_line("Leeks")])
    said = tool_text(answered)
    assert "arrived as a draft" in said
    assert "saved as" not in said
    assert (
        'It was named "Lentil soup (2)" because the household already has '
        '"Lentil soup".' in said
    )


async def test_a_renamed_share_that_arrives_saved_is_told_as_it_always_was(
    house: RealDb,
) -> None:
    answered = await _share_twice(house, True, lines=[_shared_line("Rice", **RICE)])
    recipe_id = answered["structuredContent"]["recipe_id"]
    assert tool_text(answered) == (
        'Imported "Lentil soup (2)" as a recipe '
        f"[recipe_id: {recipe_id}]: 1 ingredient matched foods the household "
        "already had, 0 ingredients added as new foods. It was saved as "
        '"Lentil soup (2)" because the household already has "Lentil soup".'
    )


async def test_a_problem_that_is_not_about_numbers_does_not_follow_the_no_numbers_reason(
    house: RealDb,
) -> None:
    set_strict_macros(house, True)
    answered = await call_tool(
        OWNER,
        "import_shared_recipe",
        {
            "document": json.dumps(
                _draft_shared_doc(
                    _shared_line("Leeks"), _shared_line("Rice", **RICE), steps=None
                )
            )
        },
    )
    assert not failed(answered), tool_text(answered)
    said = tool_text(answered)
    assert "still need numbers: Leeks needs its" in said
    assert "still need numbers: Add the steps" not in said
    assert said.index("It also needs this: Add the steps.") > said.index(
        "Leeks needs its"
    )


def _draft_note_for(*problems: service.Problem) -> str:
    from foodable_api.domains.recipes import tools

    return tools._draft_note(  # pyright: ignore[reportPrivateUsage]
        service.SharedImportResult(
            recipe=_draft_recipe(),
            ingredients=[],
            matched=0,
            created=0,
            renamed_from=None,
            problems=problems,
        )
    )


_NUMBERS = service.Problem(
    "ingredient_no_macros",
    "Leek bunch (the usual of Leek) needs its protein and fat. Give that product its "
    "numbers, or swap the line to another food.",
    "l1",
    None,
)
_STEPS = service.Problem("no_instructions", "Add the steps.", None, None)
_TAIL = "the person whether to save it. It is deleted after 7 days unless it is saved."


def test_a_draft_note_with_only_numbers_says_which_foods_still_need_them() -> None:
    assert _draft_note_for(_NUMBERS) == (
        " It arrived as a draft, not a saved recipe, because some of its foods still "
        f"need numbers: {_NUMBERS.message} Then ask {_TAIL}"
    )


def test_a_draft_note_with_only_problems_that_are_not_about_numbers_says_no_such_thing() -> (
    None
):
    assert _draft_note_for(_STEPS) == (
        " It arrived as a draft, not a saved recipe, because it still needs this: Add "
        f"the steps. Then ask {_TAIL}"
    )


def test_a_draft_note_with_both_keeps_the_numbers_apart_from_the_other_problems() -> (
    None
):
    assert _draft_note_for(_NUMBERS, _STEPS) == (
        " It arrived as a draft, not a saved recipe, because some of its foods still "
        f"need numbers: {_NUMBERS.message} It also needs this: Add the steps. Then "
        f"ask {_TAIL}"
    )


def test_a_draft_note_with_no_problem_left_just_asks() -> None:
    assert _draft_note_for() == (
        f" It arrived as a draft, not a saved recipe. Ask {_TAIL}"
    )


async def test_the_verify_tool_names_a_draft_s_short_line_and_a_saved_recipe_s_never(
    house: RealDb,
) -> None:
    set_strict_macros(house, True)
    draft_id = await _draft()
    named = await call_tool(OWNER, "verify_recipe", {"recipe_id": draft_id})
    assert [p["code"] for p in named["structuredContent"]["problems"]] == [
        "ingredient_no_macros"
    ]
    assert named["structuredContent"]["ready_to_save"] is False
    set_strict_macros(house, False)
    other = await _draft(name="Another soup")
    assert (await _save(other))[0]
    set_strict_macros(house, True)
    saved = await call_tool(OWNER, "verify_recipe", {"recipe_id": other})
    assert saved["structuredContent"]["problems"] == []


# ---- what the refreshes do to a food that arrived with borrowed numbers


def _columns(real: RealDb, food_id: str) -> tuple[Any, ...]:
    return real.rows(
        "select nutrition_source, off_source_id, calories::float8, protein_g::float8, "
        "carbs_g::float8, fat_g::float8, nutrition_basis, quick_logged "
        "from public.foods where id = %s",
        (food_id,),
    )[0]


@pytest.mark.parametrize(
    ("numbers", "wanted_pick"),
    [
        # Four borrowed numbers are the food's own columns: no refresh gives such a food
        # a pick (the one match is made when its recipe arrives).
        pytest.param(RICE, (None, None), id="all four macros"),
        pytest.param({"calories": 130}, (None, "3333333333333"), id="one macro"),
    ],
)
async def test_neither_the_daily_open_food_facts_refresh_nor_the_fallback_refresh_changes_borrowed_numbers_or_gives_four_of_them_a_pick(
    house: RealDb, numbers: dict[str, Any], wanted_pick: tuple[str | None, str | None]
) -> None:
    from foodable_api.core import off_sync
    from foodable_api.core.flags import configure_overlay
    from tests.core.test_off_sync import (
        AGENT,
        _process_state,  # pyright: ignore[reportPrivateUsage]
    )

    before = _process_state()
    off_sync.configure("us", AGENT)
    try:
        await _refreshes_leave_numbers_alone(house, numbers, wanted_pick)
    finally:
        off_sync.configure(*before)
        configure_overlay({})


async def _refreshes_leave_numbers_alone(
    house: RealDb, numbers: dict[str, Any], wanted_pick: tuple[str | None, str | None]
) -> None:
    from foodable_api.core import off_sync
    from foodable_api.core.actor import SystemActor
    from foodable_api.core.db import run
    from tests.core.test_off_sync import (
        _a_concept_with_one_usable_row,  # pyright: ignore[reportPrivateUsage]
        _follow_on,  # pyright: ignore[reportPrivateUsage]
        _stored_fallback,  # pyright: ignore[reportPrivateUsage]
    )

    house.execute("truncate public.off_products, public.off_import_seen")
    house.execute("truncate public.off_concepts")
    await _a_concept_with_one_usable_row(house)
    _follow_on(house)
    await _receive(
        _draft_shared_doc(_shared_line("Oat flakes", own_numbers=False, **numbers))
    )
    oats = _id_of(house, "Oat flakes")
    house.execute(
        "update public.foods set concept = 'en:oat-flakes' where id = %s", (oats,)
    )
    held = _columns(house, oats)
    assert held[:2] == ("openfoodfacts", None)
    async with run(SystemActor()) as tx:
        followed = await off_sync.follow_off_changes(tx)
        await off_sync.refresh_off_fallbacks(tx, followed)
    assert _columns(house, oats) == held  # no number, source, basis or mark moved
    # The numbers stay as they arrived. A food short of a macro is given the concept's
    # row as a pick beside them; four borrowed numbers read the food's own columns.
    assert _stored_fallback(house, oats) == wanted_pick


async def test_the_share_document_a_link_serves_carries_both_keys_and_leaves_them_out_otherwise(
    house: RealDb,
) -> None:
    _flag_on(house, "mcp-share-links")
    result = await _receive(
        _draft_shared_doc(
            _shared_line("Rice", **RICE),
            _shared_line("Onion", **RICE),
            _shared_line("Lunch bowl", 1, "each", quick_logged=True, **RICE),
        )
    )
    onion = _id_of(house, "Onion")
    product = "00000000-0000-4000-8000-0f0000000003"
    house.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "generic_food_id, calories, protein_g, carbs_g, fat_g, nutrition_source) "
        "values (%s, %s, 'food', 'Brand onion', 'brand onion', %s, 40, 1, 9, 0.1, "
        "'manual')",
        (product, HOUSEHOLD_ID, onion),
    )
    house.execute(
        "update public.foods set usual_product_id = %s where id = %s", (product, onion)
    )
    made = await _rest(
        house,
        "POST",
        "/api/v1/recipes/share-links",
        {"kind": "recipe", "recipe_id": result.recipe.id},
    )
    token = made.json()["url"].rsplit("/s/", 1)[1]
    served_doc = await _rest(
        house, "GET", f"/api/v1/recipes/share-views/{token}/document"
    )
    assert served_doc.status_code == 200, served_doc.text
    foods = {i["food_name"]: i["food"] for i in served_doc.json()["ingredients"]}
    assert "own_numbers" not in foods["Rice"]
    assert "quick_logged" not in foods["Rice"]
    assert (foods["Onion"]["calories"], foods["Onion"]["own_numbers"]) == (40, False)
    assert foods["Lunch bowl"]["quick_logged"] is True


# --- A quick log's numbers are one serving's: only "each" counts ---------------------

_BURRITO = _named_food(
    "burrito",
    "Burrito",
    calories=850,
    protein_g=30,
    carbs_g=90,
    fat_g=35,
    quick_logged=True,
)
_RICE = _named_food("rice", "Rice", calories=130, protein_g=2.7, carbs_g=28, fat_g=0.3)
_SERVING_CATALOG = {f.id: EffectiveFood(f, None, "custom") for f in (_BURRITO, _RICE)}


def _lines(*needs: tuple[str, float, str | None]) -> list[Ingredient]:
    return [
        Ingredient(
            id=f"line-{n}",
            household_id=H,
            recipe_id="meal-prep",
            display_name=food_id.title(),
            quantity=None if unit is None else Quantity(amount, unit),
            food_id=food_id,
            sort_order=n,
            note=None if unit is not None else "to taste",
        )
        for n, (food_id, amount, unit) in enumerate(needs)
    ]


@pytest.mark.parametrize("weight", [None, 340.0])
def test_a_recipe_line_of_each_of_a_quick_log_counts_its_numbers_whatever_weight_it_holds(
    weight: float | None,
) -> None:
    burrito = dataclasses.replace(_BURRITO, grams_per_each=weight)
    catalog = {"burrito": EffectiveFood(burrito, None, "custom")}
    macros = service.macros_for_person(_lines(("burrito", 2, "each")), 2, 2, catalog)
    assert (macros["calories"], macros["incomplete"]) == (1700, False)


@pytest.mark.parametrize("unit", ["g", "kg", "ml", "tbsp", "cup", "pint"])
def test_a_recipe_line_in_a_weight_or_volume_of_a_quick_log_is_the_no_nutrition_gap_and_counts_nothing(
    unit: str,
) -> None:
    lines = _lines(("burrito", 300, unit), ("rice", 100, "g"))
    gaps = service.ingredient_gaps(lines[0], _SERVING_CATALOG["burrito"])
    assert [g.reason for g in gaps] == ["no_nutrition"]
    assert gaps[0].message == "Burrito: no nutrition — add it, or pick a usual product"
    macros = service.macros_for_person(lines, 1, 1, _SERVING_CATALOG)
    # 300 g of the burrito beside 100 g of rice counts only the rice.
    assert (macros["calories"], macros["incomplete"]) == (130, True)


def test_a_quick_log_s_each_line_is_no_gap_and_a_line_with_an_unknown_unit_keeps_its_gap() -> (
    None
):
    each, serving = _lines(("burrito", 2, "each"), ("burrito", 1, "serving"))
    assert service.ingredient_gaps(each, _SERVING_CATALOG["burrito"]) == []
    assert [
        g.reason for g in service.ingredient_gaps(serving, _SERVING_CATALOG["burrito"])
    ] == ["unknown_unit"]


def test_a_draft_s_check_asks_for_nutrition_on_a_quick_log_s_weight_line_and_not_its_each_line() -> (
    None
):
    each, grams = _lines(("burrito", 2, "each"), ("burrito", 300, "g"))
    entry = _SERVING_CATALOG["burrito"]
    assert service.ingredient_gap_kinds(each, entry) == []
    assert service.ingredient_gap_kinds(grams, entry) == ["nutrition"]


def test_a_recipe_s_caffeine_counts_a_quick_log_s_each_line_and_no_weight_line() -> (
    None
):
    coffee = dataclasses.replace(_BURRITO, caffeine_mg=80)
    catalog = {"burrito": EffectiveFood(coffee, None, "custom")}
    each, grams = _lines(("burrito", 2, "each"), ("burrito", 300, "g"))
    assert service._recipe_caffeine([each], 1, 1, catalog) == 160  # pyright: ignore[reportPrivateUsage]
    assert service._recipe_caffeine([grams], 1, 1, catalog) is None  # pyright: ignore[reportPrivateUsage]


def _burrito_under_a_usual(usual_weight: float | None) -> EffectiveFood:
    """What ``effective_food`` makes of the quick-logged burrito filed under a usual
    product that has numbers (and, perhaps, a weight per piece)."""
    usual = dataclasses.replace(
        _named_food(
            "usual-burrito",
            "Usual burrito",
            calories=700,
            protein_g=25,
            carbs_g=80,
            fat_g=30,
            grams_per_each=usual_weight,
        ),
        generic_food_id="burrito",
    )
    plain = dataclasses.replace(_BURRITO, usual_product_id="usual-burrito")
    return foods_service.effective_food(plain, {usual.id: usual})


def test_an_each_line_of_a_quick_log_whose_numbers_come_from_a_usual_is_read_as_any_food_s() -> (
    None
):
    """Under a usual product with numbers the food's own are not in use, so its weight
    per piece and its grams count as for any food."""
    under = _burrito_under_a_usual(None)
    line = _lines(("burrito", 2, "each"))[0]
    assert [g.reason for g in service.ingredient_gaps(line, under)] == [
        "missing_grams_per_each"
    ]
    grams = _lines(("burrito", 300, "g"))[0]
    assert service.ingredient_gaps(grams, under) == []


def test_a_to_taste_line_of_a_quick_log_is_the_no_amount_gap_it_always_was() -> None:
    (line,) = _lines(("burrito", 0, None))
    assert [
        g.reason for g in service.ingredient_gaps(line, _SERVING_CATALOG["burrito"])
    ] == ["no_amount"]


def _burrito_stock(amount: float, unit: str) -> Any:
    from foodable_api.domains.kitchen import service as kitchen_service

    return kitchen_service.Item(
        id="held",
        household_id=H,
        location_id="l",
        kind="food",
        display_name="Burrito",
        amount=amount,
        unit=unit,
        food_id="burrito",
    )


@pytest.mark.parametrize("weight", [None, 340.0, 100.0])
def test_a_quick_log_in_the_fridge_covers_no_need_given_by_weight(
    weight: float | None,
) -> None:
    burrito = dataclasses.replace(_BURRITO, grams_per_each=weight)
    catalog = {"burrito": EffectiveFood(burrito, None, "custom")}
    stock = [_burrito_stock(2, "each")]
    assert (
        service.already_have_tag(Quantity(300, "g"), "burrito", stock, catalog) is None
    )
    tag = service.already_have_tag(Quantity(2, "each"), "burrito", stock, catalog)
    assert tag is not None
    assert tag.cover == "full"


def test_a_quick_log_under_a_usual_with_numbers_is_covered_by_the_usual_s_weight() -> (
    None
):
    catalog = {"burrito": _burrito_under_a_usual(50)}
    tag = service.already_have_tag(
        Quantity(100, "g"), "burrito", [_burrito_stock(2, "each")], catalog
    )
    assert tag is not None
    assert tag.cover == "full"


@pytest.mark.parametrize("weight", [None, 340.0])
def test_a_quick_log_need_by_weight_is_not_met_by_stock_counted_in_each(
    weight: float | None,
) -> None:
    burrito = dataclasses.replace(_BURRITO, grams_per_each=weight)
    catalog = {"burrito": EffectiveFood(burrito, None, "custom")}
    short = service.missing_from_needs(
        [_burrito_entry(Quantity(300, "g"))],
        [service.StockRow(Quantity(2, "each"), "burrito")],
        catalog,
    )
    (line,) = short
    assert line.unknown is True
    assert line.have is None
    assert line.need == Quantity(300, "g")


def _burrito_and_a_product_of_it(
    burrito: EffectiveFood, *, burrito_first: bool
) -> list[service.MissingLine]:
    """One recipe meal that needs 2 each of the burrito and 300 g of a deli wrap of 50 g
    an item filed under it: one food family, two kinds of unit, in either order."""
    wrap = _named_food(
        "wrap", "Deli wrap", generic_food_id="burrito", grams_per_each=50
    )
    catalog = {"burrito": burrito, "wrap": EffectiveFood(wrap, None, "own")}
    meal = service.MealNeed("m", "p", "P", "2026-11-12", "dinner", 1, None)
    lines = [
        service.NeedLine("Burrito", "burrito", Quantity(2, "each")),
        service.NeedLine("Deli wrap", "wrap", Quantity(300, "g")),
    ]
    if not burrito_first:
        lines.reverse()
    return service.missing_from_needs([service.NeedEntry(meal, lines, 1)], [], catalog)


@pytest.mark.parametrize(
    ("burrito_first", "together"),
    [(True, 980), (False, 400)],
    ids=["the quick log first", "the product first"],
)
def test_a_family_with_a_quick_log_in_it_counts_a_product_s_weight_apart_in_either_order(
    burrito_first: bool, together: float
) -> None:
    """The family's group is marked whichever line starts it: 300 g and 2 each are two
    needs, and 300 g is not made of a weight per piece. The weight a group reads is
    the first line's that has one (340 g for the burrito first, 50 g for the wrap)."""
    burrito = dataclasses.replace(_BURRITO, grams_per_each=340)
    short = _burrito_and_a_product_of_it(
        EffectiveFood(burrito, None, "custom"), burrito_first=burrito_first
    )
    assert [line.need for line in short] == [Quantity(300, "g"), Quantity(2, "each")]
    # With its own numbers not in use (under a usual with numbers, or not a quick log)
    # the weight converts, and the two units are one need, as for any food.
    ordinary = EffectiveFood(
        dataclasses.replace(burrito, quick_logged=False), None, "custom"
    )
    for read in (ordinary, _burrito_under_a_usual(340)):
        (joined,) = _burrito_and_a_product_of_it(read, burrito_first=burrito_first)
        assert joined.need == Quantity(together, "g")


@pytest.mark.parametrize(
    ("quick_logged", "usual", "notices"),
    [(True, False, 1), (True, True, 0), (False, False, 0)],
    ids=[
        "a quick log whose own numbers are in use",
        "a quick log under a usual with numbers",
        "a food that is no quick log",
    ],
)
def test_the_missing_notice_counts_the_list_s_pieces_of_a_burrito_by_the_weight_in_use(
    quick_logged: bool, usual: bool, notices: int
) -> None:
    """340 g are needed and 2 each of a burrito that weighs 340 g are on the list: the
    pieces cover it where they convert, and are no amount of grams where the burrito's
    own numbers are one serving's."""
    from foodable_api.domains.kitchen import service as kitchen_service

    burrito = dataclasses.replace(
        _BURRITO,
        quick_logged=quick_logged,
        grams_per_each=340,
        usual_product_id="usual-burrito" if usual else None,
    )
    deli = dataclasses.replace(
        _named_food(
            "usual-burrito",
            "Usual burrito",
            calories=700,
            protein_g=25,
            carbs_g=80,
            fat_g=30,
        ),
        generic_food_id="burrito",
    )
    listed = [burrito, deli] if usual else [burrito]
    on_the_list = kitchen_service.Line(
        id="listed",
        household_id=H,
        store_id="store",
        section_id="section",
        kind="food",
        display_name="Burrito",
        amount=2,
        unit="each",
        food_id="burrito",
        checked=False,
        source="manual",
        source_fridge_item_id=None,
        note=None,
    )
    need = service.MealNeed("m", "p", "P", "2026-11-12", "dinner", 1, None)
    missing = service.MissingLine(
        "burrito",
        "Burrito",
        Quantity(340, "g"),
        None,
        Quantity(340, "g"),
        False,
        False,
        [need],
    )
    found = service.plan_missing_notices(
        missing=[missing],
        lines=[on_the_list],
        foods_by_id=foods_service.effective_foods_from_listed(listed),
        today="2026-11-10",
    )
    assert len(found) == notices


def _burrito_entry(need: Quantity) -> Any:
    meal = service.MealNeed("m", "p", "P", "2026-11-12", "dinner", 1, None)
    return service.NeedEntry(meal, [service.NeedLine("Burrito", "burrito", need)], 1)


# ============================================================================
# What a recipe import does with a line that names no food of the caller's
#
# What a recipe import does with a line that names no food of the caller's.
#
# Three outcomes, in this order, for every way in (a website link, a pasted caption, text
# pasted through the web, an agent's text import and a shared recipe):
#
# - a food of the household that the line's name stands for is used, whatever numbers it
#   has;
# - else, when the name has an ingredient and the copy of Open Food Facts gives a product
#   for it, a new plain food that reads that product, measured line or not;
# - else a measured line makes no food and waits in the draft as the words it came in; a
#   line with no amount makes a plain food as it always did.
#
# A line with no amount (``to taste``, ``a pinch``, ``some``, ``optional``, no note at
# all) is the line with no quantity: the same test the numbers check
# (``ingredient_no_macros``) uses to leave it alone.
# ============================================================================


BASIL_ROWS = [
    ("0000000000101", "Basil"),
    ("0000000000102", "Basil, fresh herbs"),
    ("0000000000103", "Dried basil flakes"),
]
EGG_ROWS = [
    ("0000000000201", "Eggs"),
    ("0000000000202", "Large eggs"),
    ("0000000000203", "Free range eggs"),
]
BASIL_CODE = "0000000000101"
NOT_FOUND_QUINOA_RINSED = (
    '"100 g Quinoa, rinsed" was not found. Pick a food for it, or add one.'
)
_IMP_STEPS = "1. Stir"
_IMP_FOUR = {"calories": 130, "protein_g": 2.7, "carbs_g": 28, "fat_g": 0.3}


@pytest.fixture
def import_house(real_db: RealDb) -> RealDb:
    """A household with ``strict-macros`` on, and a whole copy that has rows for basil
    and eggs only: a measured line no food or product answers is not found."""
    seed_household(real_db)
    seed_import_copy(real_db, {"en:basil": BASIL_ROWS, "en:egg": EGG_ROWS})
    set_strict_macros(real_db, True)
    return real_db


async def _imp_text(
    *lines: service.ImportLine, name: str = "Pesto", **over: Any
) -> service.TextImport:
    """The agent's ``import_recipe_from_text`` with these lines."""
    fields: dict[str, Any] = {"instructions": _IMP_STEPS, "instructions_given": True}
    fields.update(over)
    return await service.import_recipe_from_text(
        OWNER,
        household_id=HOUSEHOLD_ID,
        creator_id=OWNER_ID,
        text="pasted",
        name=name,
        lines=lines,
        **fields,
    )


async def _imp_web(text: str) -> service.ImportOutcome:
    """Text pasted into the household's page."""
    return await service.import_recipe_from_shared_text(
        OWNER,
        household_id=HOUSEHOLD_ID,
        creator_id=OWNER_ID,
        text=text,
        text_origin="pasted",
    )


def _imp_foods(real: RealDb, household_id: str = HOUSEHOLD_ID) -> list[tuple[str, Any]]:
    """Each live food as ``(name, fallback_off_code)``, by name."""
    return [
        (str(name), code)
        for name, code in real.rows(
            "select name, fallback_off_code from public.foods "
            "where household_id = %s order by name",
            (household_id,),
        )
    ]


def _imp_lines(real: RealDb, recipe_id: str) -> list[tuple[str, str | None]]:
    """The recipe's lines as ``(display name, note)``, in order."""
    return [
        (str(name), note)
        for name, note in real.rows(
            "select display_name, note from public.recipe_ingredients "
            "where recipe_id = %s order by sort_order",
            (recipe_id,),
        )
    ]


def _imp_unresolved(real: RealDb, recipe_id: str) -> list[str]:
    return list(
        real.scalar(
            "select unresolved_lines from public.recipe_imports where recipe_id = %s",
            (recipe_id,),
        )
        or []
    )


async def _imp_calories(real: RealDb, name: str) -> Any:
    """What the food named so reads (``effective_foods_by_ids``)."""
    food_id = str(real.scalar("select id from public.foods where name = %s", (name,)))
    async with run(OWNER) as tx:
        got = await foods_service.effective_foods_by_ids(
            FoodsStore(tx), HOUSEHOLD_ID, [food_id]
        )
    return got[food_id].food.calories


# ---- a measured line nothing answers, while strict-macros is off


async def _imp_through(entry: str) -> tuple[str, list[str]]:
    """``100 g Quinoa`` imported by an agent's text (``entry`` "agent") or as text
    pasted into the page ("page"): the draft's id and the codes of its problems."""
    if entry == "agent":
        made = await _imp_text(service.ImportLine("Quinoa", 100, "g"))
        return made.recipe.id, [p.code for p in made.problems]
    outcome = await _imp_web("Pesto\nIngredients\n100 g Quinoa\nSteps\n1. Stir")
    assert outcome.recipe_id is not None
    return outcome.recipe_id, [p.code for p in outcome.problems]


def _imp_amounts(real: RealDb, recipe_id: str) -> list[tuple[str, float, str]]:
    return [
        (str(name), float(amount), str(unit))
        for name, amount, unit in real.rows(
            "select display_name, amount, unit from public.recipe_ingredients "
            "where recipe_id = %s order by sort_order",
            (recipe_id,),
        )
    ]


@pytest.mark.parametrize("entry", ["agent", "page"])
async def test_a_measured_line_nothing_answers_is_a_plain_food_while_strict_macros_is_off(
    import_house: RealDb, entry: str
) -> None:
    set_strict_macros(import_house, False)
    recipe_id, codes = await _imp_through(entry)
    assert _imp_foods(import_house) == [("Quinoa", None)]
    assert _imp_amounts(import_house, recipe_id) == [("Quinoa", 100.0, "g")]
    assert _imp_unresolved(import_house, recipe_id) == []
    assert "unresolved_lines" not in codes
    saved, _, problems, _ = await service.save_recipe_draft(
        service.Db(OWNER), HOUSEHOLD_ID, recipe_id
    )
    assert saved, [p.code for p in problems]


@pytest.mark.parametrize("entry", ["agent", "page"])
async def test_the_same_line_is_not_found_while_strict_macros_is_on(
    import_house: RealDb, entry: str
) -> None:
    set_strict_macros(import_house, True)
    recipe_id, codes = await _imp_through(entry)
    assert _imp_foods(import_house) == []
    assert _imp_amounts(import_house, recipe_id) == []
    assert _imp_unresolved(import_house, recipe_id) == ["100 g Quinoa"]
    assert "unresolved_lines" in codes
    assert await _imp_blocked(recipe_id) == ["no_ingredients", "unresolved_lines"]


@pytest.mark.parametrize("entry", ["agent", "page"])
@pytest.mark.parametrize("strict", [False, True])
async def test_the_flag_is_read_once_per_import_so_the_two_looks_at_the_lines_agree(
    import_house: RealDb, monkeypatch: pytest.MonkeyPatch, entry: str, strict: bool
) -> None:
    """The import looks at its lines, holds the foods it found and looks again. The
    flag is turned over between the two looks: the answer is still the first's."""
    set_strict_macros(import_house, strict)
    hold = service.hold_resolved_foods

    async def turning_it_over(
        tx: Any, household_id: str, resolve: Any, food_ids: Any
    ) -> Any:
        looks: list[None] = []

        async def look() -> Any:
            got = await resolve()
            looks.append(None)
            if len(looks) == 1:
                set_strict_macros(import_house, not strict)
            return got

        return await hold(tx, household_id, look, food_ids)

    monkeypatch.setattr(service, "hold_resolved_foods", turning_it_over)
    recipe_id, _ = await _imp_through(entry)
    assert (_imp_unresolved(import_house, recipe_id) == ["100 g Quinoa"]) is strict
    assert (_imp_amounts(import_house, recipe_id) == []) is strict
    assert _imp_foods(import_house) == ([] if strict else [("Quinoa", None)])


# ---- the order of the lines changes nothing, whoever gave them


class _DraftedError(Exception):
    """What an import made, carried out of a transaction that is rolled back, so that
    every order of the same lines starts from the same household."""


async def _imp_drafted(
    entry: str, lines: tuple[tuple[str, bool], ...]
) -> tuple[Any, ...]:
    """These ``(name, measured)`` lines imported in this order, by an agent's text
    (``entry`` "agent") or as text pasted into the page ("page"): the recipe's lines as
    ``(amount, unit, note, the food's identity key)``, the lines it kept as unresolved,
    and the foods the household holds after it, sorted, in a transaction that is rolled
    back."""
    try:
        async with run(OWNER) as tx:
            if entry == "agent":
                drafted = await _imp_text(
                    *(
                        service.ImportLine(
                            name,
                            1 if measured else None,
                            "cup" if measured else None,
                            None if measured else "to taste",
                        )
                        for name, measured in lines
                    )
                )
                recipe_id = drafted.recipe.id
            else:
                body = "\n".join(
                    f"1 cup {name}" if measured else f"{name}, to taste"
                    for name, measured in lines
                )
                outcome = await _imp_web(f"Pesto\nIngredients\n{body}\nSteps\n1. Stir")
                assert outcome.recipe_id is not None
                recipe_id = outcome.recipe_id
            placed = await tx.fetch(
                "select i.amount, i.unit, i.note, f.normalized_name from "
                "public.recipe_ingredients i join public.foods f on f.id = i.food_id "
                "where i.recipe_id = %s order by 4, 1, 2, 3",
                (recipe_id,),
            )
            kept = await tx.fetch(
                "select unresolved_lines from public.recipe_imports where recipe_id = %s",
                (recipe_id,),
            )
            held = await tx.fetch(
                "select normalized_name, fallback_off_code from public.foods order by 1"
            )
            raise _DraftedError(
                [tuple(row.values()) for row in placed],
                sorted(kept[0]["unresolved_lines"] or []),
                [tuple(row.values()) for row in held],
            )
    except _DraftedError as drafted_it:
        return drafted_it.args


@pytest.mark.parametrize("entry", ["agent", "page"])
@pytest.mark.parametrize(
    ("lines", "not_found", "foods"),
    [
        pytest.param(
            [("chopped basil", True), ("chopped basil", False), ("Basil", True)],
            [],
            [("basil", BASIL_CODE), ("salt", None)],
            id="a pick's prepared form, measured and to taste, and the name",
        ),
        pytest.param(
            [("chopped zzyzx", False), ("Zzyzx", False)],
            [],
            [("salt", None), ("zzyzx", None)],
            id="two names with no amount, one narrowing to the other",
        ),
        pytest.param(
            [("chopped zzyzx", True), ("Zzyzx", False), ("chopped zzyzx", False)],
            ["1 cup chopped zzyzx"],
            [("salt", None), ("zzyzx", None)],
            id="a name nothing knows, measured, and two lines with no amount",
        ),
        pytest.param(
            [
                ("chopped basil", True),
                ("Basil", False),
                ("chopped zzyzx", False),
                ("Zzyzx", True),
            ],
            ["1 cup Zzyzx"],
            [("basil", BASIL_CODE), ("chopped zzyzx", None), ("salt", None)],
            id="two names and their prepared forms",
        ),
    ],
)
async def test_the_same_lines_in_any_order_make_the_same_draft_whether_an_agent_or_a_page_gave_them(
    import_house: RealDb,
    entry: str,
    lines: list[tuple[str, bool]],
    not_found: list[str],
    foods: list[tuple[str, str | None]],
) -> None:
    await household_has_foods("Salt")
    for order in itertools.permutations(lines):
        placed, unresolved, held = await _imp_drafted(entry, order)
        assert len(placed) + len(unresolved) == len(lines), order
        assert unresolved == not_found, order
        assert held == foods, order


@pytest.mark.parametrize("entry", ["agent", "page"])
async def test_a_prepared_form_of_a_name_with_a_pick_stands_on_the_food_that_holds_it_in_any_order(
    import_house: RealDb, entry: str
) -> None:
    """ "1 cup chopped basil", "chopped basil, to taste" and "1 cup Basil": the one food,
    Basil, with the pick, and no line left to settle."""
    lines = (("chopped basil", True), ("chopped basil", False), ("Basil", True))
    for order in itertools.permutations(lines):
        placed, unresolved, foods = await _imp_drafted(entry, order)
        assert unresolved == []
        assert [food for *_, food in placed] == ["basil", "basil", "basil"]
        assert foods == [("basil", BASIL_CODE)]


@pytest.mark.parametrize("entry", ["agent", "page"])
async def test_a_prepared_form_alone_is_not_found_while_the_name_it_narrows_to_has_no_food(
    import_house: RealDb, entry: str
) -> None:
    placed, unresolved, foods = await _imp_drafted(entry, (("chopped basil", True),))
    assert placed == []
    assert unresolved == ["1 cup chopped basil"]
    assert foods == []


# ---- a food another write makes while an import waits


async def test_a_name_another_write_takes_between_the_look_and_the_write_is_the_household_s_food_both_lines_stand_on(
    import_house: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ "Pepper, to taste" and "1 tsp Pepper" are looked up, and no household food has
    the name; before the import writes, another person adds "Pepper". The import's
    write loses the name and goes on in the same transaction: that food is the
    household's, whatever numbers it has, so the measured line stands on it too, and
    nothing is made twice."""
    write = foods_service.insert_food
    taken: list[str] = []

    async def another_adds_pepper_first(
        store: FoodsStore, food: foods_service.Food, **fields: Any
    ) -> foods_service.Food:
        if food.name == "Pepper" and not taken:
            taken.append("")  # before the other write's own insert comes through here

            async def add_pepper() -> None:
                async with run(OWNER) as tx:
                    other = await foods_service.find_or_create_manual_food(
                        FoodsStore(tx), HOUSEHOLD_ID, "food", "Pepper"
                    )
                    taken[0] = other.id

            # In a context of its own: its own transaction, committed before this one
            # writes.
            await asyncio.get_running_loop().create_task(
                add_pepper(), context=contextvars.Context()
            )
        return await write(store, food, **fields)

    monkeypatch.setattr(foods_service, "insert_food", another_adds_pepper_first)
    drafted = await _imp_text(
        service.ImportLine("Pepper", None, None, "to taste"),
        service.ImportLine("Pepper", 1, "tsp"),
    )
    assert taken[0] != ""
    assert [i.food_id for i in drafted.ingredients] == [taken[0]] * 2
    assert _imp_unresolved(import_house, drafted.recipe.id) == []
    assert _imp_foods(import_house) == [("Pepper", None)]


# ---- an agent's text import


async def test_an_agent_import_uses_a_household_food_reads_the_copy_and_leaves_the_rest_unresolved(
    import_house: RealDb,
) -> None:
    await household_has_foods("Eggs")
    made = await _imp_text(
        service.ImportLine("Eggs", 2, "each"),
        service.ImportLine("Basil", 5, "g"),
        service.ImportLine("Quinoa", 100, "g", "rinsed"),
        service.ImportLine("Salt", None, None, "to taste"),
        service.ImportLine("Pepper", 1, "pinch"),
    )
    assert _imp_lines(import_house, made.recipe.id) == [
        ("Eggs", None),
        ("Basil", None),
        ("Salt", "to taste"),
    ]
    # No food for a measured line nothing answers; the plain foods are Eggs (the
    # household's own), Basil (reads a product) and Salt (a line with no amount).
    assert _imp_foods(import_house) == [
        ("Basil", BASIL_CODE),
        ("Eggs", "0000000000201"),
        ("Salt", None),
    ]
    assert _imp_unresolved(import_house, made.recipe.id) == [
        "100 g Quinoa, rinsed",
        "1 pinch Pepper",
    ]
    assert [(p.code, p.line) for p in made.problems] == [
        ("unresolved_lines", "100 g Quinoa, rinsed"),
        ("unresolved_lines", "1 pinch Pepper"),
    ]
    assert made.verification == "unverified"
    assert await _imp_calories(import_house, "Basil") == 400


@pytest.mark.parametrize(
    ("line", "text"),
    [
        (service.ImportLine("Avocado", 2, "each", "ripe"), "2 each Avocado, ripe"),
        (service.ImportLine("Avocado", 2.5, "cup"), "2.5 cup Avocado"),
        (service.ImportLine("Avocado", 3), "3 Avocado"),
        (service.ImportLine(" Avocado ", 1, " ", " sliced "), "1 Avocado, sliced"),
    ],
)
async def test_an_agent_s_unresolved_line_keeps_its_amount_unit_name_and_note_as_one_text(
    import_house: RealDb, line: service.ImportLine, text: str
) -> None:
    made = await _imp_text(line)
    assert _imp_unresolved(import_house, made.recipe.id) == [text]
    assert made.ingredients == []


@pytest.mark.parametrize("break_it", COPY_NOT_WHOLE.values(), ids=COPY_NOT_WHOLE.keys())
async def test_an_agent_import_finds_no_product_while_the_copy_is_not_whole(
    import_house: RealDb, break_it: str
) -> None:
    await household_has_foods("Eggs")
    import_house.execute(break_it)
    made = await _imp_text(
        service.ImportLine("Eggs", 2, "each"),
        service.ImportLine("Basil", 5, "g"),
        service.ImportLine("Salt", None, None, "to taste"),
    )
    assert [name for name, _ in _imp_lines(import_house, made.recipe.id)] == [
        "Eggs",
        "Salt",
    ]
    assert _imp_unresolved(import_house, made.recipe.id) == ["5 g Basil"]
    assert [name for name, _ in _imp_foods(import_house)] == ["Eggs", "Salt"]


async def test_a_line_with_a_food_id_places_that_food_whatever_numbers_it_has(
    import_house: RealDb,
) -> None:
    await household_has_foods("Quinoa")
    food_id = str(import_house.scalar("select id from public.foods"))
    made = await _imp_text(service.ImportLine("grain", 100, "g", food_id=food_id))
    assert _imp_unresolved(import_house, made.recipe.id) == []
    assert [i.food_id for i in made.ingredients] == [food_id]


async def test_new_food_and_on_similar_decide_only_whether_similar_foods_are_asked_about(
    import_house: RealDb,
) -> None:
    """``new_food`` keeps no food of its own making: a measured line nothing answers
    stays unresolved with it or without. What it still says is that the person has
    answered the question about similar foods, so a line with it is not asked about."""
    await household_has_foods("Quinoa flour")
    asked = service.ImportLine("Quinoa", 100, "g")
    with pytest.raises(foods_service.SimilarFoodsError):
        await _imp_text(asked, on_similar="ask")
    confirmed = service.ImportLine("Quinoa", 100, "g", new_food=True)
    made = await _imp_text(confirmed, on_similar="ask")
    assert _imp_unresolved(import_house, made.recipe.id) == ["100 g Quinoa"]
    assert [n for n, _ in _imp_foods(import_house)] == ["Quinoa flour"]


async def test_two_lines_of_one_new_name_make_one_food_in_an_agent_import(
    import_house: RealDb,
) -> None:
    made = await _imp_text(
        service.ImportLine("Basil", 5, "g"),
        service.ImportLine("basil", 1, "cup"),
        service.ImportLine("Salt", None, None, "to taste"),
        service.ImportLine("salt", None, None, "a pinch"),
    )
    assert _imp_foods(import_house) == [("Basil", BASIL_CODE), ("Salt", None)]
    assert len({i.food_id for i in made.ingredients}) == 2


@pytest.mark.parametrize("measured_first", [True, False])
async def test_a_measured_line_does_not_stand_on_the_plain_food_a_line_with_no_amount_made(
    import_house: RealDb, measured_first: bool
) -> None:
    lines = [
        service.ImportLine("Quinoa", 100, "g"),
        service.ImportLine("Quinoa", None, None, "to taste"),
    ]
    if not measured_first:
        lines.reverse()
    made = await _imp_text(*lines)
    assert _imp_unresolved(import_house, made.recipe.id) == ["100 g Quinoa"]
    assert [n for n, _ in _imp_lines(import_house, made.recipe.id)] == ["Quinoa"]
    assert _imp_foods(import_house) == [("Quinoa", None)]


async def test_an_agent_import_that_fails_after_its_foods_were_chosen_makes_nothing(
    import_house: RealDb,
) -> None:
    with pytest.raises(service.RecipeInputError):
        await _imp_text(
            service.ImportLine("Basil", 5, "g"),
            service.ImportLine("Salt", None, None, "to taste"),
            instructions="x" * 20_001,
        )
    assert _imp_foods(import_house) == []
    assert import_house.scalar("select count(*) from public.recipes") == 0


@pytest.mark.parametrize("to_taste", [False, True])
async def test_two_agent_imports_at_once_of_one_new_name_make_one_food(
    import_house: RealDb, to_taste: bool
) -> None:
    line = (
        service.ImportLine("Salt", None, None, "to taste")
        if to_taste
        else service.ImportLine("Basil", 5, "g")
    )
    first, second = await asyncio.gather(
        _imp_text(line, name="One"), _imp_text(line, name="Two")
    )
    assert len(_imp_foods(import_house)) == 1
    assert first.ingredients[0].food_id == second.ingredients[0].food_id


# ---- text pasted through the web and a link


_PASTED = """Basil pasta
Ingredients
2 eggs
5 g basil
100 g quinoa
salt, to taste
1 pinch pepper
1. Stir everything."""


async def test_text_pasted_through_the_web_files_its_lines_the_same_three_ways(
    import_house: RealDb,
) -> None:
    await household_has_foods("Eggs")
    out = await _imp_web(_PASTED)
    assert out.status == "unverified_needs_review"
    assert out.unresolved_lines == ("100 g quinoa",)
    assert out.recipe_id is not None
    assert [n for n, _ in _imp_lines(import_house, out.recipe_id)] == [
        "Eggs",
        "basil",
        "salt",
        "pepper",
    ]
    assert _imp_unresolved(import_house, out.recipe_id) == ["100 g quinoa"]
    assert [(p.code, p.line) for p in out.problems] == [
        ("unresolved_lines", "100 g quinoa")
    ]
    assert service.import_outcome_message(out) == (
        "Imported as a draft: 1 line needs checking."
    )
    assert dict(_imp_foods(import_house))["basil"] == BASIL_CODE


async def test_two_lines_of_one_new_name_in_pasted_text_make_one_food(
    import_house: RealDb,
) -> None:
    out = await _imp_web("Pesto\n5 g basil\nbasil, to taste\n1. Stir")
    assert out.recipe_id is not None
    assert [n for n, _ in _imp_foods(import_house)] == ["basil"]
    assert [n for n, _ in _imp_lines(import_house, out.recipe_id)] == ["basil", "basil"]


@pytest.mark.parametrize("break_it", COPY_NOT_WHOLE.values(), ids=COPY_NOT_WHOLE.keys())
async def test_pasted_text_finds_no_product_while_the_copy_is_not_whole(
    import_house: RealDb, break_it: str
) -> None:
    import_house.execute(break_it)
    out = await _imp_web("Pesto\n5 g basil\nsalt, to taste\n1. Stir")
    assert out.unresolved_lines == ("5 g basil",)
    assert _imp_foods(import_house) == [("salt", None)]


async def test_a_pasted_import_that_fails_later_makes_no_food(
    import_house: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    class LaterError(Exception): ...

    async def failing(*_a: Any, **_k: Any) -> Any:
        raise LaterError

    monkeypatch.setattr(service, "create_recipe", failing)
    with pytest.raises(LaterError):
        await _imp_web("Pesto\n5 g basil\nsalt, to taste\n1. Stir")
    assert _imp_foods(import_house) == []


_CAPTION = "Pesto\n5 g basil\n100 g quinoa\nsalt, to taste\n1. Stir\n2. Serve."


async def test_a_pasted_caption_of_a_linked_post_names_the_lines_it_did_not_find(
    import_house: RealDb,
) -> None:
    got = await call_tool(
        OWNER,
        "import_recipe_from_url",
        {
            "url": "https://www.tiktok.com/@cook/video/7000000000000000009",
            "text": _CAPTION,
        },
    )
    assert not failed(got), tool_text(got)
    out = got["structuredContent"]
    assert out["unresolved_lines"] == ["100 g quinoa"]
    assert [(p["code"], p.get("line")) for p in out["problems"]] == [
        ("unresolved_lines", "100 g quinoa")
    ]
    assert out["message"] == "Imported as a draft: 1 line needs checking."
    assert dict(_imp_foods(import_house))["basil"] == BASIL_CODE


_PAGE = """<html><head><script type="application/ld+json">%s</script></head></html>"""
_RECIPE_LD = {
    "@context": "https://schema.org",
    "@type": "Recipe",
    "name": "Pesto",
    "recipeIngredient": ["5 g basil", "100 g quinoa", "salt, to taste"],
    "recipeInstructions": ["Stir.", "Serve."],
}


class _ImpFetcher(safe_fetch.SafeFetcher):
    async def robots_allows(self, url: str) -> bool:
        return True

    async def fetch_page(self, url: str, **_: Any) -> safe_fetch.FetchOutcome:
        return safe_fetch.FetchOk(url, 200, "text/html", _PAGE % json.dumps(_RECIPE_LD))


async def test_a_recipe_website_s_lines_are_filed_the_same_three_ways(
    import_house: RealDb,
) -> None:
    out = await service.import_recipe_from_url(
        OWNER,
        household_id=HOUSEHOLD_ID,
        creator_id=OWNER_ID,
        url="https://example.com/pesto",
        fetcher=_ImpFetcher(),
        readers={"tiktok": False, "facebook": False},
    )
    assert out.unresolved_lines == ("100 g quinoa",)
    assert out.recipe_id is not None
    assert [n for n, _ in _imp_lines(import_house, out.recipe_id)] == ["basil", "salt"]
    assert dict(_imp_foods(import_house))["basil"] == BASIL_CODE


@pytest.mark.parametrize("break_it", COPY_NOT_WHOLE.values(), ids=COPY_NOT_WHOLE.keys())
async def test_a_pasted_caption_of_a_linked_post_finds_no_product_while_the_copy_is_not_whole(
    import_house: RealDb, break_it: str
) -> None:
    import_house.execute(break_it)
    got = await call_tool(
        OWNER,
        "import_recipe_from_url",
        {
            "url": "https://www.tiktok.com/@cook/video/7000000000000000009",
            "text": _CAPTION,
        },
    )
    assert not failed(got), tool_text(got)
    out = got["structuredContent"]
    assert out["unresolved_lines"] == ["5 g basil", "100 g quinoa"]
    assert [p["line"] for p in out["problems"] if p["code"] == "unresolved_lines"] == [
        "5 g basil",
        "100 g quinoa",
    ]
    assert out["message"] == "Imported as a draft: 2 lines need checking."
    assert _imp_foods(import_house) == [("salt", None)]


@pytest.mark.parametrize("break_it", COPY_NOT_WHOLE.values(), ids=COPY_NOT_WHOLE.keys())
async def test_a_recipe_website_finds_no_product_while_the_copy_is_not_whole(
    import_house: RealDb, break_it: str
) -> None:
    import_house.execute(break_it)
    out = await service.import_recipe_from_url(
        OWNER,
        household_id=HOUSEHOLD_ID,
        creator_id=OWNER_ID,
        url="https://example.com/pesto",
        fetcher=_ImpFetcher(),
        readers={"tiktok": False, "facebook": False},
    )
    assert out.unresolved_lines == ("5 g basil", "100 g quinoa")
    assert out.recipe_id is not None
    assert [n for n, _ in _imp_lines(import_house, out.recipe_id)] == ["salt"]
    assert _imp_foods(import_house) == [("salt", None)]


class _OrderFetcher(_ImpFetcher):
    def __init__(self, lines: list[str]) -> None:
        self.lines = lines

    async def fetch_page(self, url: str, **_: Any) -> safe_fetch.FetchOutcome:
        ld = {**_RECIPE_LD, "recipeIngredient": self.lines}
        return safe_fetch.FetchOk(url, 200, "text/html", _PAGE % json.dumps(ld))


async def _imp_by(way: str, lines: list[str]) -> service.ImportOutcome:
    """The same ingredient lines through a caption with its link, text shared with no
    link, or a website's page."""
    if way == "website":
        return await service.import_recipe_from_url(
            OWNER,
            household_id=HOUSEHOLD_ID,
            creator_id=OWNER_ID,
            url="https://example.com/bowl",
            fetcher=_OrderFetcher(lines),
            readers={"tiktok": False, "facebook": False},
        )
    text = "Quinoa bowl\nIngredients\n" + "\n".join(lines) + "\n1. Stir."
    if way == "shared":
        return await _imp_web(text)
    return await service.import_recipe_from_url(
        OWNER,
        household_id=HOUSEHOLD_ID,
        creator_id=OWNER_ID,
        url="https://www.tiktok.com/@cook/video/7000000000000000009",
        fetcher=_ImpFetcher(),
        readers={"tiktok": False, "facebook": False},
        text=text,
    )


@pytest.mark.parametrize("way", ["caption", "shared", "website"])
@pytest.mark.parametrize(
    ("strict", "extra", "order"),
    [
        # Nothing is "not found" with the switch off: the lines the page could not read
        # stay in the order they were read in, the same as before the switch existed.
        (False, [], ["200g flour 100g sugar", "0 g salt"]),
        # A line no food stands on joins them in the page's order.
        (
            True,
            ["100 g quinoa"],
            ["0 g salt", "100 g quinoa", "200g flour 100g sugar"],
        ),
    ],
)
async def test_the_unresolved_lines_keep_their_order_unless_a_line_is_not_found(
    import_house: RealDb, way: str, strict: bool, extra: list[str], order: list[str]
) -> None:
    set_strict_macros(import_house, strict)
    lines = [
        "0 g salt",
        *extra,
        "200g flour 100g sugar",
        "5 g basil",
    ]
    out = await _imp_by(way, lines)
    assert out.recipe_id is not None
    assert list(out.unresolved_lines) == order
    assert _imp_unresolved(import_house, out.recipe_id) == order
    assert [p.line for p in out.problems if p.code == "unresolved_lines"] == order
    stored = json.loads(
        str(
            import_house.scalar(
                "select problems::text from public.recipe_imports where recipe_id = %s",
                (out.recipe_id,),
            )
        )
    )
    assert [p["line"] for p in stored if p["code"] == "unresolved_lines"] == order


# ---- what the agent's answers say


async def test_the_agent_s_import_answer_names_each_line_that_was_not_found(
    import_house: RealDb,
) -> None:
    got = await call_tool(
        OWNER,
        "import_recipe_from_text",
        {
            "text": "Pesto\n5 g basil\n100 g quinoa\nBasil pasta",
            "name": "Pesto",
            "yield_portions": 2,
            "instructions": "Stir.",
            "ingredients": [
                {"name": "Basil", "amount": 5, "unit": "g"},
                {"name": "Quinoa", "amount": 100, "unit": "g", "note": "rinsed"},
            ],
            "on_similar": "create",
        },
    )
    assert not failed(got), tool_text(got)
    out = got["structuredContent"]
    assert [(p["code"], p.get("line")) for p in out["problems"]] == [
        ("unresolved_lines", "100 g Quinoa, rinsed")
    ]
    assert out["ready_to_save"] is False
    assert [i["display_name"] for i in out["ingredients"]] == ["Basil"]
    assert NOT_FOUND_QUINOA_RINSED in tool_text(got)
    assert "couldn't be read" not in tool_text(got)


# ---- settling a line that was not found


async def _imp_draft(real: RealDb) -> str:
    """A draft with one line a household food answers (Eggs) and one it did not
    (``100 g Quinoa``). Made while ``strict-macros`` is on, which is what leaves the
    line not found; the flag is turned off after, so settling it is about the line and
    not about the numbers of the food picked."""
    await household_has_foods("Eggs")
    made = await _imp_text(
        service.ImportLine("Eggs", 2, "each"), service.ImportLine("Quinoa", 100, "g")
    )
    assert _imp_unresolved(real, made.recipe.id) == ["100 g Quinoa"]
    set_strict_macros(real, False)
    return made.recipe.id


async def _imp_blocked(recipe_id: str) -> list[str]:
    saved, _, problems, _ = await service.save_recipe_draft(
        service.Db(OWNER), HOUSEHOLD_ID, recipe_id
    )
    assert not saved
    return [p.code for p in problems]


async def test_an_unresolved_line_blocks_the_check_and_the_save_until_it_is_settled(
    import_house: RealDb,
) -> None:
    recipe_id = await _imp_draft(import_house)
    assert await _imp_blocked(recipe_id) == ["unresolved_lines"]
    checked = await call_tool(OWNER, "verify_recipe", {"recipe_id": recipe_id})
    assert [p["code"] for p in checked["structuredContent"]["problems"]] == [
        "unresolved_lines"
    ]
    assert checked["structuredContent"]["ready_to_save"] is False


async def _imp_variant(recipe_id: str) -> None:
    """A person's version of the draft: more eggs."""
    db = service.Db(OWNER)
    [line] = [
        i for i in await db.list_ingredients(HOUSEHOLD_ID, recipe_id) if i.quantity
    ]
    await service.set_recipe_variant(
        db,
        household_id=HOUSEHOLD_ID,
        recipe_id=recipe_id,
        user_id=OWNER_ID,
        action="amount",
        ingredient_id=line.id,
        amount=3,
        unit="each",
    )


@pytest.mark.parametrize("with_variant", [False, True])
async def test_a_person_settles_a_line_by_the_food_they_pick(
    import_house: RealDb, with_variant: bool
) -> None:
    recipe_id = await _imp_draft(import_house)
    if with_variant:
        await _imp_variant(recipe_id)
    await household_has_foods("Quinoa")
    quinoa = str(
        import_house.scalar("select id from public.foods where name = 'Quinoa'")
    )
    added = await service.resolve_line_as_ingredient(
        OWNER,
        HOUSEHOLD_ID,
        recipe_id,
        "100 g Quinoa",
        food_id=quinoa,
        name=None,
        amount=100,
        unit="g",
        on_similar="ask",
    )
    assert added.food_id == quinoa
    assert _imp_unresolved(import_house, recipe_id) == []
    saved, _, problems, _ = await service.save_recipe_draft(
        service.Db(OWNER), HOUSEHOLD_ID, recipe_id
    )
    assert saved
    assert problems == []


@pytest.mark.parametrize("with_variant", [False, True])
async def test_a_person_settles_a_line_by_naming_it_the_usual_way(
    import_house: RealDb, with_variant: bool
) -> None:
    recipe_id = await _imp_draft(import_house)
    if with_variant:
        await _imp_variant(recipe_id)
    added = await service.resolve_line_as_ingredient(
        OWNER,
        HOUSEHOLD_ID,
        recipe_id,
        "100 g Quinoa",
        food_id=None,
        name="Quinoa",
        amount=100,
        unit="g",
        on_similar="create",
    )
    assert added.display_name == "Quinoa"
    assert _imp_unresolved(import_house, recipe_id) == []
    set_strict_macros(import_house, False)
    assert (
        await service.save_recipe_draft(service.Db(OWNER), HOUSEHOLD_ID, recipe_id)
    )[0]


@pytest.mark.parametrize("with_variant", [False, True])
async def test_a_person_settles_a_line_by_dropping_it(
    import_house: RealDb, with_variant: bool
) -> None:
    recipe_id = await _imp_draft(import_house)
    if with_variant:
        await _imp_variant(recipe_id)
    _, _, removed = await service.resolve_unresolved_lines(
        service.Db(OWNER), HOUSEHOLD_ID, recipe_id, ["100 g Quinoa"]
    )
    assert removed == 1
    assert (
        await service.save_recipe_draft(service.Db(OWNER), HOUSEHOLD_ID, recipe_id)
    )[0]


@pytest.mark.parametrize("with_variant", [False, True])
@pytest.mark.parametrize("how", ["by id", "by dropping"])
async def test_an_agent_settles_a_line_with_the_check(
    import_house: RealDb, with_variant: bool, how: str
) -> None:
    recipe_id = await _imp_draft(import_house)
    if with_variant:
        await _imp_variant(recipe_id)
    if how == "by id":
        await household_has_foods("Quinoa")
        quinoa = str(
            import_house.scalar("select id from public.foods where name = 'Quinoa'")
        )
        added = await call_tool(
            OWNER,
            "add_recipe_ingredient",
            {"recipe_id": recipe_id, "food_id": quinoa, "amount": 100, "unit": "g"},
        )
        assert not failed(added), tool_text(added)
    got = await call_tool(
        OWNER,
        "verify_recipe",
        {"recipe_id": recipe_id, "resolved_lines": ["100 g Quinoa"]},
    )
    assert not failed(got), tool_text(got)
    assert got["structuredContent"]["problems"] == []
    assert got["structuredContent"]["ready_to_save"] is True


async def test_a_line_that_is_still_unresolved_is_not_cleared_by_another_one_s_name(
    import_house: RealDb,
) -> None:
    recipe_id = await _imp_draft(import_house)
    got = await call_tool(
        OWNER,
        "verify_recipe",
        {"recipe_id": recipe_id, "resolved_lines": ["100 g Millet"]},
    )
    assert [p["code"] for p in got["structuredContent"]["problems"]] == [
        "unresolved_lines"
    ]


# ---- the kind of a line that is not placed: read and found no food, or not read


def _not_found(line: str) -> str:
    return f'"{line}" was not found. Pick a food for it, or add one.'


def _unreadable(line: str) -> str:
    return f'"{line}" couldn\'t be read as an ingredient.'


def _imp_stored(real: RealDb, recipe_id: str) -> list[dict[str, Any]]:
    """The import row's problems exactly as they are stored."""
    return list(
        real.scalar(
            "select problems from public.recipe_imports where recipe_id = %s",
            (recipe_id,),
        )
        or []
    )


async def _imp_messages(recipe_id: str) -> list[str]:
    """What the agent's check says of the draft's unresolved lines now."""
    got = await call_tool(OWNER, "verify_recipe", {"recipe_id": recipe_id})
    assert not failed(got), tool_text(got)
    return [
        p["message"]
        for p in got["structuredContent"]["problems"]
        if p["code"] == "unresolved_lines"
    ]


_MIXED = """Quinoa bowl
Ingredients
100 g quinoa
200g flour 100g sugar
5 g basil
1 cup millet
1. Stir."""
_MIXED_MESSAGES = [
    _not_found("100 g quinoa"),
    _unreadable("200g flour 100g sugar"),
    _not_found("1 cup millet"),
]


async def _imp_mixed_draft(real: RealDb) -> str:
    """A pasted draft whose lines were: not found, not readable, placed, not found."""
    out = await _imp_web(_MIXED)
    assert out.recipe_id is not None
    return out.recipe_id


async def test_a_line_no_food_stands_on_is_not_found_and_one_that_could_not_be_read_says_so(
    import_house: RealDb,
) -> None:
    out = await _imp_web(_MIXED)
    assert [(p.message, p.reason) for p in out.problems] == [
        (_MIXED_MESSAGES[0], "not_found"),
        (_MIXED_MESSAGES[1], None),
        (_MIXED_MESSAGES[2], "not_found"),
    ]
    assert out.recipe_id is not None
    assert await _imp_messages(out.recipe_id) == _MIXED_MESSAGES
    got = await call_tool(OWNER, "get_recipe", {"id": out.recipe_id})
    for message in _MIXED_MESSAGES:
        assert message in tool_text(got)


async def test_unresolved_lines_keep_the_order_the_page_gave_them(
    import_house: RealDb,
) -> None:
    """A line it could not read and a line it did not find stand where the page had
    them (the lines it could not read used to come first)."""
    recipe_id = await _imp_mixed_draft(import_house)
    assert _imp_unresolved(import_house, recipe_id) == [
        "100 g quinoa",
        "200g flour 100g sugar",
        "1 cup millet",
    ]
    assert [p["line"] for p in _imp_stored(import_house, recipe_id)] == [
        "100 g quinoa",
        "200g flour 100g sugar",
        "1 cup millet",
    ]


async def test_a_website_s_unresolved_lines_keep_the_order_the_page_gave_them(
    import_house: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    ordered = {
        **_RECIPE_LD,
        "recipeIngredient": [
            "100 g quinoa",
            "200g flour 100g sugar",
            "5 g basil",
            "1 cup millet",
        ],
    }
    monkeypatch.setitem(globals(), "_RECIPE_LD", ordered)
    out = await service.import_recipe_from_url(
        OWNER,
        household_id=HOUSEHOLD_ID,
        creator_id=OWNER_ID,
        url="https://example.com/pesto",
        fetcher=_ImpFetcher(),
        readers={"tiktok": False, "facebook": False},
    )
    assert out.unresolved_lines == (
        "100 g quinoa",
        "200g flour 100g sugar",
        "1 cup millet",
    )
    assert [p.message for p in out.problems if p.code == "unresolved_lines"] == (
        _MIXED_MESSAGES
    )


async def test_the_agent_s_answers_carry_the_words_and_never_the_kind(
    import_house: RealDb,
) -> None:
    got = await call_tool(
        OWNER,
        "import_recipe_from_text",
        {
            "text": "Pesto\n5 g basil\n100 g quinoa",
            "name": "Pesto",
            "yield_portions": 2,
            "instructions": "Stir.",
            "ingredients": [
                {"name": "Basil", "amount": 5, "unit": "g"},
                {"name": "Quinoa", "amount": 100, "unit": "g"},
            ],
            "on_similar": "create",
        },
    )
    assert not failed(got), tool_text(got)
    recipe_id = got["structuredContent"]["recipe"]["id"]
    checked = await call_tool(OWNER, "verify_recipe", {"recipe_id": recipe_id})
    fetched = await call_tool(OWNER, "get_recipe", {"id": recipe_id})
    for answer in (got, checked):
        [problem] = answer["structuredContent"]["problems"]
        assert set(problem) == {"code", "message", "ingredient_id", "line"}
        assert problem["message"] == _not_found("100 g Quinoa")
    assert _not_found("100 g Quinoa") in tool_text(got)
    assert _not_found("100 g Quinoa") in tool_text(checked)
    assert _not_found("100 g Quinoa") in tool_text(fetched)
    assert "reason" not in json.dumps(fetched["structuredContent"])


async def test_a_draft_stored_before_kinds_existed_keeps_todays_words(
    import_house: RealDb,
) -> None:
    """A row as the code before this wrote it: the problem with its four keys, and the
    line's words as they were."""
    recipe_id = await _imp_draft(import_house)
    import_house.execute(
        "update public.recipe_imports set problems = %s::jsonb where recipe_id = %s",
        (
            json.dumps(
                [
                    {
                        "code": "unresolved_lines",
                        "message": _unreadable("100 g Quinoa"),
                        "ingredientId": None,
                        "line": "100 g Quinoa",
                    }
                ]
            ),
            recipe_id,
        ),
    )
    assert await _imp_messages(recipe_id) == [_unreadable("100 g Quinoa")]
    assert _imp_stored(import_house, recipe_id) == [
        {
            "code": "unresolved_lines",
            "message": _unreadable("100 g Quinoa"),
            "ingredientId": None,
            "line": "100 g Quinoa",
        }
    ]
    import_house.execute(
        "update public.recipe_imports set problems = '[]'::jsonb where recipe_id = %s",
        (recipe_id,),
    )
    assert await _imp_messages(recipe_id) == [_unreadable("100 g Quinoa")]


async def test_every_write_of_the_problems_keeps_each_line_s_kind(
    import_house: RealDb,
) -> None:
    """The kind lives in the import row's problems, so each thing that works them out
    again must put it back: the check, an edit that checks, settling one line and
    leaving another, dropping one, and the save that is refused."""
    recipe_id = await _imp_mixed_draft(import_house)
    # The lines were not found while the flag was on; settling one by a name makes a
    # food with no numbers, which the flag would refuse.
    set_strict_macros(import_house, False)

    def stored() -> list[tuple[str, Any]]:
        return [
            (p["line"], p.get("reason")) for p in _imp_stored(import_house, recipe_id)
        ]

    kinds = [
        ("100 g quinoa", "not_found"),
        ("200g flour 100g sugar", None),
        ("1 cup millet", "not_found"),
    ]
    assert stored() == kinds
    # the check, an edit that checks (a note on a line), the refused save
    await service.recheck_recipe(service.Db(OWNER), HOUSEHOLD_ID, recipe_id)
    assert stored() == kinds
    db = service.Db(OWNER)
    [basil] = await db.list_ingredients(HOUSEHOLD_ID, recipe_id)
    await service.set_recipe_variant(
        db,
        household_id=HOUSEHOLD_ID,
        recipe_id=recipe_id,
        user_id=OWNER_ID,
        action="amount",
        ingredient_id=basil.id,
        amount=7,
        unit="g",
    )
    assert stored() == kinds
    saved, _, _, _ = await service.save_recipe_draft(db, HOUSEHOLD_ID, recipe_id)
    assert not saved
    assert stored() == kinds
    assert await _imp_messages(recipe_id) == _MIXED_MESSAGES
    # settling the first by naming it leaves the other two as they were
    await service.resolve_line_as_ingredient(
        OWNER,
        HOUSEHOLD_ID,
        recipe_id,
        "100 g quinoa",
        food_id=None,
        name="Quinoa",
        amount=100,
        unit="g",
        on_similar="create",
    )
    assert stored() == kinds[1:]
    assert await _imp_messages(recipe_id) == _MIXED_MESSAGES[1:]
    # dropping the one that could not be read leaves the one not found
    await service.resolve_unresolved_lines(
        service.Db(OWNER), HOUSEHOLD_ID, recipe_id, ["200g flour 100g sugar"]
    )
    assert stored() == kinds[2:]
    assert await _imp_messages(recipe_id) == _MIXED_MESSAGES[2:]


@pytest.mark.parametrize("tool", ["discard_recipe_draft", "remove_recipe_ingredient"])
async def test_an_undo_brings_the_kind_back_with_the_row(
    import_house: RealDb, tool: str
) -> None:
    from foodable_api.core.guard import undo_agent_action

    import_house.execute("update public.household_members set agents_can_delete = true")
    recipe_id = await _imp_mixed_draft(import_house)
    before = _imp_stored(import_house, recipe_id)
    assert [p.get("reason") for p in before] == ["not_found", None, "not_found"]
    if tool == "discard_recipe_draft":
        args = {"recipe_id": recipe_id}
    else:
        [basil] = await service.Db(OWNER).list_ingredients(HOUSEHOLD_ID, recipe_id)
        args = {"recipe_id": recipe_id, "ingredient_id": basil.id}
    done = await call_tool(OWNER, tool, args)
    assert not failed(done), tool_text(done)
    action = import_house.scalar(
        "select id::text from public.agent_actions where tool = %s", (tool,)
    )
    undone = await undo_agent_action(HOUSEHOLD_ID, OWNER_ID, str(action))
    assert undone.status == "undone", undone.message
    assert _imp_stored(import_house, recipe_id) == before
    assert await _imp_messages(recipe_id) == _MIXED_MESSAGES


async def test_two_equal_lines_keep_their_kinds_one_each_in_the_order_stored(
    import_house: RealDb,
) -> None:
    """Equal text is always one kind in an import (the same words are read and looked
    for the same way), so this only decides a row made by hand: the nth line of a text
    takes the nth kind stored for that text, a line with no kind stored being one that
    could not be read."""
    recipe_id = await _imp_draft(import_house)
    import_house.execute(
        "update public.recipe_imports set unresolved_lines = %s::jsonb, "
        "problems = %s::jsonb where recipe_id = %s",
        (
            json.dumps(["x", "x", "x"]),
            json.dumps(
                [
                    {
                        "code": "unresolved_lines",
                        "line": "x",
                        "message": "",
                        "reason": r,
                    }
                    for r in ("not_found", None)
                ]
            ),
            recipe_id,
        ),
    )
    assert await _imp_messages(recipe_id) == [
        _not_found("x"),
        _unreadable("x"),
        _unreadable("x"),
    ]
    await service.recheck_recipe(service.Db(OWNER), HOUSEHOLD_ID, recipe_id)
    assert [p.get("reason") for p in _imp_stored(import_house, recipe_id)] == [
        "not_found",
        None,
        None,
    ]
    _, _, removed = await service.resolve_unresolved_lines(
        service.Db(OWNER), HOUSEHOLD_ID, recipe_id, ["x"]
    )
    assert removed == 3
    assert _imp_stored(import_house, recipe_id) == []


async def test_two_equal_lines_in_one_import_are_both_not_found_and_settled_together(
    import_house: RealDb,
) -> None:
    made = await _imp_text(
        service.ImportLine("Quinoa", 100, "g"), service.ImportLine("Quinoa", 100, "g")
    )
    assert await _imp_messages(made.recipe.id) == [_not_found("100 g Quinoa")] * 2
    assert [
        p.get("reason")
        for p in _imp_stored(import_house, made.recipe.id)
        if p["code"] == "unresolved_lines"
    ] == ["not_found", "not_found"]
    _, _, removed = await service.resolve_unresolved_lines(
        service.Db(OWNER), HOUSEHOLD_ID, made.recipe.id, ["100 g Quinoa"]
    )
    assert removed == 2


async def test_a_row_with_a_kind_is_still_read_as_one_with_four_keys(
    import_house: RealDb,
) -> None:
    """For a roll back: the code before kinds reads a problem's ``code``, ``message``,
    ``ingredientId`` and ``line`` and nothing else, so a kind is one more key beside
    those, and a line that could not be read has the four keys it always had."""
    recipe_id = await _imp_mixed_draft(import_house)
    keys = [set(p) for p in _imp_stored(import_house, recipe_id)]
    base = {"code", "message", "ingredientId", "line"}
    found = base | {"reason", "name", "amount", "unit"}
    assert keys == [found, base, found]
    for stored in _imp_stored(import_house, recipe_id):
        assert {k: stored[k] for k in base} == {
            "code": "unresolved_lines",
            "message": stored["message"],
            "ingredientId": None,
            "line": stored["line"],
        }


# ---- what a line that was not found was read as

_READ_KEYS = ("name", "amount", "unit", "note")
_QUINOA_READ = {"name": "quinoa", "amount": 100, "unit": "g"}


def _quinoa_line_read() -> service.LineRead:
    return service.LineRead("quinoa", 100, "g")


_MILLET_READ = {"name": "millet", "amount": 1, "unit": "cup"}
_MIXED_READS: list[tuple[str, dict[str, Any]]] = [
    ("100 g quinoa", _QUINOA_READ),
    ("200g flour 100g sugar", {}),
    ("1 cup millet", _MILLET_READ),
]


def _imp_reads(real: RealDb, recipe_id: str) -> list[tuple[str, dict[str, Any]]]:
    """Each stored unresolved-line problem as ``(line, what it was read as)``: the
    ``name``, ``amount``, ``unit`` and ``note`` keys it has."""
    return [
        (p["line"], {k: p[k] for k in _READ_KEYS if k in p})
        for p in _imp_stored(real, recipe_id)
        if p["code"] == "unresolved_lines"
    ]


@pytest.mark.parametrize(
    ("line", "read"),
    [
        (
            service.ImportLine("Quinoa", 100, "g", "rinsed"),
            {"name": "Quinoa", "amount": 100, "unit": "g", "note": "rinsed"},
        ),
        (service.ImportLine("Rice", 2), {"name": "Rice", "amount": 2}),
        (
            service.ImportLine(" Brown \n rice ", 1.5, " cup ", " very\r\nwell "),
            {"name": "Brown rice", "amount": 1.5, "unit": "cup", "note": "very well"},
        ),
    ],
    ids=["all four", "a name and an amount", "as the words are put in the text"],
)
async def test_a_line_not_found_keeps_the_amount_unit_name_and_note_the_agent_gave(
    import_house: RealDb, line: service.ImportLine, read: dict[str, Any]
) -> None:
    made = await _imp_text(line)
    [text] = _imp_unresolved(import_house, made.recipe.id)
    assert [
        p for p in _imp_stored(import_house, made.recipe.id) if p["line"] is not None
    ] == [
        {
            "code": "unresolved_lines",
            "message": _not_found(text),
            "ingredientId": None,
            "line": text,
            "reason": "not_found",
            **read,
        }
    ]
    assert [(p.line, p.read) for p in made.problems if p.line is not None] == [
        (text, service.LineRead(**read))
    ]


@pytest.mark.parametrize("way", ["pasted text", "a recipe website", "a caption"])
async def test_every_way_in_keeps_what_a_line_not_found_was_read_as(
    import_house: RealDb, way: str
) -> None:
    if way == "pasted text":
        out = await _imp_web("Pesto\n5 g basil\n100 g quinoa\n1. Stir")
    else:
        out = await service.import_recipe_from_url(
            OWNER,
            household_id=HOUSEHOLD_ID,
            creator_id=OWNER_ID,
            url=(
                "https://example.com/pesto"
                if way == "a recipe website"
                else "https://www.instagram.com/p/ABC/"
            ),
            fetcher=_ImpFetcher(),
            readers={"tiktok": False, "facebook": False},
            text=None if way == "a recipe website" else _CAPTION,
        )
    assert out.recipe_id is not None
    assert _imp_reads(import_house, out.recipe_id) == [("100 g quinoa", _QUINOA_READ)]
    assert [p.read for p in out.problems] == [_quinoa_line_read()]


async def test_a_note_a_page_gave_a_line_not_found_is_kept_with_it(
    import_house: RealDb,
) -> None:
    out = await _imp_web("Pesto\n5 g basil\n100 g quinoa, rinsed\n1. Stir")
    assert out.recipe_id is not None
    assert _imp_reads(import_house, out.recipe_id) == [
        ("100 g quinoa, rinsed", {**_QUINOA_READ, "note": "rinsed"})
    ]


async def test_every_write_of_the_problems_keeps_what_each_not_found_line_was_read_as(
    import_house: RealDb,
) -> None:
    """What a line was read as lives in the import row's problems beside its kind, so
    each thing that works them out again puts it back: the check, an edit that
    checks, the save that is refused, the agent's check, settling one line and
    leaving the others, and dropping one."""
    recipe_id = await _imp_mixed_draft(import_house)
    assert _imp_reads(import_house, recipe_id) == _MIXED_READS
    await service.recheck_recipe(service.Db(OWNER), HOUSEHOLD_ID, recipe_id)
    assert _imp_reads(import_house, recipe_id) == _MIXED_READS
    db = service.Db(OWNER)
    [basil] = await db.list_ingredients(HOUSEHOLD_ID, recipe_id)
    await service.set_recipe_variant(
        db,
        household_id=HOUSEHOLD_ID,
        recipe_id=recipe_id,
        user_id=OWNER_ID,
        action="amount",
        ingredient_id=basil.id,
        amount=7,
        unit="g",
    )
    assert _imp_reads(import_house, recipe_id) == _MIXED_READS
    saved, _, _, _ = await service.save_recipe_draft(db, HOUSEHOLD_ID, recipe_id)
    assert not saved
    assert _imp_reads(import_house, recipe_id) == _MIXED_READS
    assert await _imp_messages(recipe_id) == _MIXED_MESSAGES
    assert _imp_reads(import_house, recipe_id) == _MIXED_READS
    await service.resolve_line_as_ingredient(
        OWNER,
        HOUSEHOLD_ID,
        recipe_id,
        "100 g quinoa",
        food_id=None,
        name="Quinoa",
        amount=100,
        unit="g",
        on_similar="create",
    )
    assert _imp_reads(import_house, recipe_id) == _MIXED_READS[1:]
    await service.resolve_unresolved_lines(
        service.Db(OWNER), HOUSEHOLD_ID, recipe_id, ["200g flour 100g sugar"]
    )
    assert _imp_reads(import_house, recipe_id) == _MIXED_READS[2:]


@pytest.mark.parametrize("tool", ["discard_recipe_draft", "remove_recipe_ingredient"])
async def test_an_undo_brings_what_a_line_was_read_as_back_with_the_row(
    import_house: RealDb, tool: str
) -> None:
    from foodable_api.core.guard import undo_agent_action

    import_house.execute("update public.household_members set agents_can_delete = true")
    recipe_id = await _imp_mixed_draft(import_house)
    before = _imp_stored(import_house, recipe_id)
    assert _imp_reads(import_house, recipe_id) == _MIXED_READS
    if tool == "discard_recipe_draft":
        args = {"recipe_id": recipe_id}
    else:
        [basil] = await service.Db(OWNER).list_ingredients(HOUSEHOLD_ID, recipe_id)
        args = {"recipe_id": recipe_id, "ingredient_id": basil.id}
    done = await call_tool(OWNER, tool, args)
    assert not failed(done), tool_text(done)
    action = import_house.scalar(
        "select id::text from public.agent_actions where tool = %s", (tool,)
    )
    undone = await undo_agent_action(HOUSEHOLD_ID, OWNER_ID, str(action))
    assert undone.status == "undone", undone.message
    assert _imp_stored(import_house, recipe_id) == before
    # the next check works the problems out again from the row the undo brought back
    assert await _imp_messages(recipe_id) == _MIXED_MESSAGES
    assert _imp_reads(import_house, recipe_id) == _MIXED_READS


async def test_two_equal_lines_keep_what_each_was_read_as_one_each_in_the_order_stored(
    import_house: RealDb,
) -> None:
    """``g Quinoa`` with an amount of 100 and ``Quinoa`` in grams are two lines read
    differently that make the same words, so the words alone do not say which read
    belongs to which: the nth line of a text takes the nth read stored for it."""
    made = await _imp_text(
        service.ImportLine("g Quinoa", 100), service.ImportLine("Quinoa", 100, "g")
    )
    reads = [
        ("100 g Quinoa", {"name": "g Quinoa", "amount": 100}),
        ("100 g Quinoa", {"name": "Quinoa", "amount": 100, "unit": "g"}),
    ]
    assert _imp_reads(import_house, made.recipe.id) == reads
    await service.recheck_recipe(service.Db(OWNER), HOUSEHOLD_ID, made.recipe.id)
    assert _imp_reads(import_house, made.recipe.id) == reads
    assert await _imp_messages(made.recipe.id) == [_not_found("100 g Quinoa")] * 2
    assert _imp_reads(import_house, made.recipe.id) == reads
    _, _, removed = await service.resolve_unresolved_lines(
        service.Db(OWNER), HOUSEHOLD_ID, made.recipe.id, ["100 g Quinoa"]
    )
    assert removed == 2
    assert _imp_reads(import_house, made.recipe.id) == []


async def test_a_draft_stored_before_reads_were_kept_has_none_and_keeps_its_words(
    import_house: RealDb,
) -> None:
    """A row as the code before this wrote it: the kind and no read."""
    recipe_id = await _imp_draft(import_house)
    old = [
        {
            "code": "unresolved_lines",
            "message": _not_found("100 g Quinoa"),
            "ingredientId": None,
            "line": "100 g Quinoa",
            "reason": "not_found",
        }
    ]
    import_house.execute(
        "update public.recipe_imports set problems = %s::jsonb where recipe_id = %s",
        (json.dumps(old), recipe_id),
    )
    row = await service.Db(OWNER).get_import(HOUSEHOLD_ID, recipe_id)
    assert row is not None
    assert [(p.reason, p.read) for p in row.problems] == [("not_found", None)]
    assert await _imp_messages(recipe_id) == [_not_found("100 g Quinoa")]
    assert _imp_stored(import_house, recipe_id) == old


async def test_the_agent_s_answers_say_nothing_of_what_a_line_was_read_as(
    import_house: RealDb,
) -> None:
    got = await call_tool(
        OWNER,
        "import_recipe_from_text",
        {
            "text": "Pesto\n100 g quinoa, rinsed",
            "name": "Pesto",
            "instructions": "Stir.",
            "ingredients": [
                {"name": "Quinoa", "amount": 100, "unit": "g", "note": "rinsed"},
            ],
            "on_similar": "create",
        },
    )
    assert not failed(got), tool_text(got)
    recipe_id = got["structuredContent"]["recipe"]["id"]
    assert _imp_reads(import_house, recipe_id) == [
        (
            "100 g Quinoa, rinsed",
            {"name": "Quinoa", "amount": 100, "unit": "g", "note": "rinsed"},
        )
    ]
    checked = await call_tool(OWNER, "verify_recipe", {"recipe_id": recipe_id})
    fetched = await call_tool(OWNER, "get_recipe", {"id": recipe_id})
    for answer in (got, checked):
        problem = next(
            p
            for p in answer["structuredContent"]["problems"]
            if p["code"] == "unresolved_lines"
        )
        assert set(problem) == {"code", "message", "ingredient_id", "line"}
        assert problem["message"] == _not_found("100 g Quinoa, rinsed")
    for answer in (got, checked, fetched):
        assert '"name": "Quinoa"' not in json.dumps(answer["structuredContent"])


# ---- the text an agent's line is kept as: one line, no padding, and a length the
# agent's check takes


def _as_a_form_posts_it(text: str) -> str:
    """A browser form sends every line break of a field as CRLF."""
    return text.replace("\r\n", "\n").replace("\n", "\r\n")


_BROKEN_LINES = [
    (service.ImportLine("Quinoa\nflour", 100, "g"), "100 g Quinoa flour"),
    (service.ImportLine("Quinoa\r\nflour", 100, "g"), "100 g Quinoa flour"),
    (
        service.ImportLine("Quinoa", 100, "g", "rinsed\nwell"),
        "100 g Quinoa, rinsed well",
    ),
    (service.ImportLine("Quinoa", 100, "g\r\n", "rinsed"), "100 g Quinoa, rinsed"),
    (service.ImportLine("Quinoa", 100, "  g  "), "100 g Quinoa"),
    (
        service.ImportLine("Quinoa \t\u00a0 flour", 100, "g\u2028", "  a\n\n b  "),
        "100 g Quinoa flour, a b",
    ),
]


@pytest.mark.parametrize(
    ("line", "text"),
    _BROKEN_LINES,
    ids=[
        "a break in the name",
        "a CRLF in the name",
        "a break in the note",
        "a CRLF after the unit",
        "a padded unit",
        "runs of white space",
    ],
)
async def test_an_agent_s_line_is_one_line_of_single_spaces_and_a_form_settles_it(
    import_house: RealDb, line: service.ImportLine, text: str
) -> None:
    made = await _imp_text(line)
    assert _imp_unresolved(import_house, made.recipe.id) == [text]
    assert [p.line for p in made.problems if p.line is not None] == [text]
    posted = _as_a_form_posts_it(text)
    assert posted == text
    await household_has_foods("Quinoa")
    quinoa = str(
        import_house.scalar("select id from public.foods where name = 'Quinoa'")
    )
    added = await service.resolve_line_as_ingredient(
        OWNER,
        HOUSEHOLD_ID,
        made.recipe.id,
        posted,
        food_id=quinoa,
        name=None,
        amount=100,
        unit="g",
        on_similar="ask",
    )
    assert added.food_id == quinoa
    assert _imp_unresolved(import_house, made.recipe.id) == []


@pytest.mark.parametrize(
    ("line", "text"),
    _BROKEN_LINES,
    ids=[
        "a break in the name",
        "a CRLF in the name",
        "a break in the note",
        "a CRLF after the unit",
        "a padded unit",
        "runs of white space",
    ],
)
async def test_an_agent_s_line_is_dropped_by_the_text_a_form_posts_for_it(
    import_house: RealDb, line: service.ImportLine, text: str
) -> None:
    made = await _imp_text(line)
    assert _imp_unresolved(import_house, made.recipe.id) == [text]
    _, _, removed = await service.resolve_unresolved_lines(
        service.Db(OWNER),
        HOUSEHOLD_ID,
        made.recipe.id,
        [_as_a_form_posts_it(text)],
    )
    assert removed == 1
    assert _imp_unresolved(import_house, made.recipe.id) == []


@pytest.mark.parametrize("name", ["q" * 2500, "a " * 1500], ids=["one word", "words"])
async def test_an_agent_s_line_is_never_longer_than_the_check_takes_a_line_to_be(
    import_house: RealDb, name: str
) -> None:
    made = await _imp_text(service.ImportLine(name, 100, "g"))
    [text] = _imp_unresolved(import_house, made.recipe.id)
    assert len(text) <= schemas.RESOLVED_LINE_MAX
    assert text == text.strip()
    assert text.startswith("100 g ")
    # the amount and the unit stay and the end is cut
    assert text.startswith(f"100 g {name[:50].strip()}")
    got = await call_tool(
        OWNER,
        "verify_recipe",
        {"recipe_id": made.recipe.id, "resolved_lines": [text]},
    )
    assert not failed(got), tool_text(got)
    assert [p["code"] for p in got["structuredContent"]["problems"]] == [
        "no_ingredients"
    ]
    assert _imp_unresolved(import_house, made.recipe.id) == []


async def test_a_line_cut_to_the_limit_ends_where_the_limit_falls(
    import_house: RealDb,
) -> None:
    made = await _imp_text(service.ImportLine("q" * 2500, 100, "g"))
    [text] = _imp_unresolved(import_house, made.recipe.id)
    assert text == "100 g " + "q" * (schemas.RESOLVED_LINE_MAX - len("100 g "))
    assert len(text) == schemas.RESOLVED_LINE_MAX


async def test_a_line_cut_to_the_limit_keeps_no_white_space_at_its_end(
    import_house: RealDb,
) -> None:
    # "100 g " is 6 characters, so the 2,000th falls on the space after an "a"
    made = await _imp_text(service.ImportLine("a " * 1500, 100, "g"))
    [text] = _imp_unresolved(import_house, made.recipe.id)
    assert len(text) == schemas.RESOLVED_LINE_MAX - 1
    assert text.endswith(" a")


async def test_two_lines_cut_to_the_same_text_behave_as_two_equal_lines(
    import_house: RealDb,
) -> None:
    made = await _imp_text(
        service.ImportLine("q" * 2500, 100, "g"),
        service.ImportLine("q" * 2600, 100, "g"),
    )
    [first, second] = _imp_unresolved(import_house, made.recipe.id)
    assert first == second
    assert len(first) == schemas.RESOLVED_LINE_MAX
    assert [
        len(read["name"]) for _, read in _imp_reads(import_house, made.recipe.id)
    ] == [
        2500,
        2600,
    ]
    assert await _imp_messages(made.recipe.id) == [_not_found(first)] * 2
    _, _, removed = await service.resolve_unresolved_lines(
        service.Db(OWNER), HOUSEHOLD_ID, made.recipe.id, [first]
    )
    assert removed == 2


# ---- how many lines of the import fixtures find a food

# The four texts and the agent's lines the recorded imports carry (15 lines in five
# imports), run one after another in one household that starts with no foods, so a
# food an earlier import made is one a later line finds.
_COUNT_TEXTS = (
    "Garlic butter shrimp\n1 lb shrimp\n4 cloves garlic\n2 tbsp butter\n"
    "Sear the shrimp, add garlic and butter.",
    "Lemony pasta (serves 2\u20133)\n\u00bd lb spaghetti\n1-2 lemons\n"
    "1\u20132 cloves garlic\n1 cup (240 ml) cream\n2 tbsp butter \u2013 softened\n"
    "salt to taste\n\nBoil. Toss.",
    "Fried rice\n2 eggs\n1 cup rice",
    "Toast\n2 slices bread",
)
_COUNT_AGENT = (("Avocado", 2, "each"), ("Lime", 1, "each"), ("Salt", 1, "pinch"))
_COUNT_CONCEPTS = (
    "shrimp",
    "garlic",
    "butter",
    "lemon",
    "cream",
    "salt",
    "egg",
    "rice",
    "avocado",
    "lime",
)
_HAD = "a food the household already had"
_PRODUCT = "a new food that reads a product"
_BARE = "a new food with no numbers"
_MISSING = "not found"


@pytest.mark.parametrize(
    ("copy", "counts"),
    [
        pytest.param(
            "whole",
            {_HAD: 3, _PRODUCT: 10, _BARE: 0, _MISSING: 2},
            id="the copy is whole",
        ),
        pytest.param(
            "none",
            {_HAD: 1, _PRODUCT: 0, _BARE: 1, _MISSING: 13},
            id="there is no copy",
        ),
    ],
)
async def test_fifteen_lines_of_the_import_fixtures_find_a_food_by_the_copy_there_is(
    real_db: RealDb, copy: str, counts: dict[str, int]
) -> None:
    """The pull request's counts, with ``strict-macros`` on: of the 15 lines, 2 are not
    found with a whole copy
    (``\u00bd lb spaghetti``, ``2 slices bread``: no ingredient of the copy stands for
    them) and 13 with none, where only the line with no amount (``salt to taste``)
    makes a food. Before the change the same 15 lines made 12 foods with no numbers
    when there was no copy, and none was ever not found (as it is with the flag off)."""
    seed_household(real_db)
    set_strict_macros(real_db, True)
    if copy == "whole":
        seed_import_copy(
            real_db,
            {
                f"en:{name}": [
                    (f"{number:03d}{row:010d}", name.capitalize()) for row in range(3)
                ]
                for number, name in enumerate(_COUNT_CONCEPTS)
            },
        )
    got = dict.fromkeys(counts, 0)

    def count(recipe_id: str, had: set[str]) -> None:
        for food_id, code in real_db.rows(
            "select i.food_id, f.fallback_off_code from public.recipe_ingredients i "
            "join public.foods f on f.id = i.food_id where i.recipe_id = %s",
            (recipe_id,),
        ):
            got[_HAD if str(food_id) in had else _PRODUCT if code else _BARE] += 1
        got[_MISSING] += len(_imp_unresolved(real_db, recipe_id))

    for text in _COUNT_TEXTS:
        had = {str(i) for (i,) in real_db.rows("select id from public.foods")}
        imported = await _imp_web(text)
        assert imported.recipe_id is not None
        count(imported.recipe_id, had)
    had = {str(i) for (i,) in real_db.rows("select id from public.foods")}
    made = await _imp_text(
        *(service.ImportLine(n, a, u, new_food=True) for n, a, u in _COUNT_AGENT),
        name="Quick guac",
    )
    count(made.recipe.id, had)
    assert sum(got.values()) == 15
    assert got == counts


# ---- a shared recipe


def _shared_food(**fields: Any) -> dict[str, Any]:
    return {
        **dict.fromkeys(
            [
                "calories",
                "protein_g",
                "carbs_g",
                "fat_g",
                "fiber_g",
                "sugar_g",
                "saturated_fat_g",
                "alcohol_g",
                "caffeine_mg",
                "grams_per_ml",
                "grams_per_each",
            ]
        ),
        **fields,
    }


def _imp_shared_doc(*lines: tuple[str, float | None, dict[str, Any]]) -> dict[str, Any]:
    return service.validate_share_document(
        {
            "version": service.SHARE_DOCUMENT_VERSION,
            "name": "Lentil soup",
            "portions": 4,
            "instructions": _IMP_STEPS,
            "tags": [],
            "ingredients": [
                {
                    "food_name": name,
                    "amount": amount,
                    "unit": None if amount is None else "g",
                    "food": _shared_food(**food),
                }
                for name, amount, food in lines
            ],
        }
    )


async def _imp_receive(
    doc: dict[str, Any], household_id: str = HOUSEHOLD_ID
) -> service.SharedImportResult:
    async with run(OWNER) as tx:
        return await service.import_shared_document(tx, household_id, OWNER_ID, doc)


def _imp_columns(real: RealDb, name: str) -> tuple[Any, ...]:
    return real.rows(
        "select nutrition_source, off_source_id, quick_logged, fallback_off_code "
        "from public.foods where household_id = %s and name = %s",
        (HOUSEHOLD_ID, name),
    )[0]


async def test_a_shared_recipe_s_new_foods_with_no_numbers_are_matched_to_the_copy_before_any_is_written(
    import_house: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    order: list[str] = []
    searched = foods_service.load_off_rows
    inserted = foods_service.insert_food

    async def searching(
        store: Any, concepts: Any, foods: Any, *a: Any, **k: Any
    ) -> Any:
        order.append(f"search {len(foods)}")
        return await searched(store, concepts, foods, *a, **k)

    async def writing(*a: Any, **k: Any) -> Any:
        order.append("write")
        return await inserted(*a, **k)

    monkeypatch.setattr(foods_service, "load_off_rows", searching)
    monkeypatch.setattr(foods_service, "insert_food", writing)
    result = await _imp_receive(
        _imp_shared_doc(("Basil", 5, {}), ("Eggs", 2, {}), ("Quinoa", 100, {}))
    )
    assert result.created == 3
    # One search for the two foods that have an ingredient, then the three writes.
    assert order == ["search 2", "write", "write", "write"]
    assert _imp_columns(import_house, "Basil")[3] == BASIL_CODE
    assert _imp_columns(import_house, "Eggs")[3] == "0000000000201"
    assert _imp_columns(import_house, "Quinoa")[3] is None
    assert await _imp_calories(import_house, "Basil") == 400


async def test_a_shared_recipe_uses_the_household_food_first_and_searches_nothing(
    import_house: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    await household_has_foods("Basil")
    held = _imp_columns(import_house, "Basil")[3]
    original = foods_service.load_off_rows
    searched: list[object] = []

    async def counting(*a: Any, **k: Any) -> Any:
        searched.append(a)
        return await original(*a, **k)

    monkeypatch.setattr(foods_service, "load_off_rows", counting)
    result = await _imp_receive(_imp_shared_doc(("Basil", 5, {})))
    assert (result.matched, result.created) == (1, 0)
    assert searched == []
    assert _imp_columns(import_house, "Basil")[3] == held


async def test_a_shared_recipe_s_borrowed_numbers_are_read_under_by_the_copy_s_product(
    import_house: RealDb,
) -> None:
    result = await _imp_receive(
        _imp_shared_doc(("Basil", 5, {**_IMP_FOUR, "own_numbers": False}))
    )
    assert result.created == 1
    source, code, quick, fallback = _imp_columns(import_house, "Basil")
    assert (source, code, quick) == ("openfoodfacts", None, False)
    assert fallback == BASIL_CODE
    # The borrowed numbers stay on the food as they arrived; what it reads is the pick's.
    assert (
        import_house.scalar(
            "select calories::float8 from public.foods where name = 'Basil'"
        )
        == _IMP_FOUR["calories"]
    )
    assert await _imp_calories(import_house, "Basil") == 400


_IMP_EVENTS = ("a refresh", "a sync file", "a taxonomy reload")


async def _imp_after(event: str, food_id: str) -> None:
    """What happens to a household's foods after a shared recipe arrived: a write's
    refresh, an Open Food Facts file (the follow step and the choice again), and the
    pass that matches the taxonomy again."""
    from foodable_api.core import off_sync
    from foodable_api.core.actor import SystemActor
    from tests.core.test_off_sync import (
        AGENT,
        _process_state,  # pyright: ignore[reportPrivateUsage]
    )

    before = _process_state()
    off_sync.configure("us", AGENT)
    try:
        if event == "a refresh":
            async with run(OWNER) as tx:
                await foods_service.refresh_for_event(
                    FoodsStore(tx), HOUSEHOLD_ID, [food_id]
                )
        elif event == "a sync file":
            async with run(SystemActor()) as tx:
                followed = await off_sync.follow_off_changes(tx)
                await off_sync.refresh_off_fallbacks(tx, followed)
        else:
            assert await off_sync.assign_concepts_and_fallbacks_all()
    finally:
        off_sync.configure(*before)


@pytest.mark.parametrize("event", _IMP_EVENTS)
async def test_the_pick_a_shared_recipe_s_borrowed_numbers_arrived_with_is_kept_by_every_later_refresh(
    import_house: RealDb, event: str
) -> None:
    await _imp_receive(
        _imp_shared_doc(("Basil", 5, {**_IMP_FOUR, "own_numbers": False}))
    )
    basil = str(import_house.scalar("select id from public.foods where name = 'Basil'"))
    assert _imp_columns(import_house, "Basil")[3] == BASIL_CODE
    await _imp_after(event, basil)
    await _imp_after(event, basil)
    assert _imp_columns(import_house, "Basil")[3] == BASIL_CODE
    assert await _imp_calories(import_house, "Basil") == 400


@pytest.mark.parametrize("event", _IMP_EVENTS)
async def test_borrowed_numbers_that_arrived_while_the_copy_was_not_whole_are_given_no_pick_once_it_is(
    import_house: RealDb, event: str
) -> None:
    import_house.execute(COPY_NOT_WHOLE["the first match has not finished"])
    await _imp_receive(
        _imp_shared_doc(("Basil", 5, {**_IMP_FOUR, "own_numbers": False}))
    )
    basil = str(import_house.scalar("select id from public.foods where name = 'Basil'"))
    assert _imp_columns(import_house, "Basil")[3] is None
    seed_import_copy(import_house, {"en:basil": BASIL_ROWS, "en:egg": EGG_ROWS})
    await _imp_after(event, basil)
    await _imp_after(event, basil)
    # The match is made once, when the recipe arrives: nothing after it gives the food
    # a pick, so it reads the numbers it arrived with.
    assert _imp_columns(import_house, "Basil")[3] is None
    assert await _imp_calories(import_house, "Basil") == _IMP_FOUR["calories"]


async def test_a_shared_recipe_s_typed_numbers_always_win(
    import_house: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    original = foods_service.load_off_rows
    searched: list[object] = []

    async def counting(*a: Any, **k: Any) -> Any:
        searched.append(a)
        return await original(*a, **k)

    monkeypatch.setattr(foods_service, "load_off_rows", counting)
    await _imp_receive(_imp_shared_doc(("Basil", 5, dict(_IMP_FOUR))))
    # Numbers typed on the food are not even looked up in the copy.
    assert searched == []
    source, _, _, fallback = _imp_columns(import_house, "Basil")
    assert (source, fallback) == ("manual", None)
    assert await _imp_calories(import_house, "Basil") == _IMP_FOUR["calories"]


async def test_a_shared_quick_log_keeps_its_mark_and_is_matched_to_nothing(
    import_house: RealDb,
) -> None:
    await _imp_receive(
        _imp_shared_doc(
            ("Basil", 1, {**_IMP_FOUR, "quick_logged": True, "own_numbers": False})
        )
    )
    _, _, quick, fallback = _imp_columns(import_house, "Basil")
    assert (quick, fallback) == (True, None)


async def test_a_product_bought_later_comes_before_the_product_a_shared_food_reads(
    import_house: RealDb,
) -> None:
    await _imp_receive(_imp_shared_doc(("Basil", 5, {})))
    basil = str(import_house.scalar("select id from public.foods where name = 'Basil'"))
    import_house.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "generic_food_id, brand, calories, protein_g, carbs_g, fat_g, "
        "nutrition_source) values (%s, %s, 'food', 'Garden basil', 'garden basil', "
        "%s, 'Garden', 35, 3, 5, 1, 'manual')",
        ("00000000-0000-4000-8000-0f0000000a01", HOUSEHOLD_ID, basil),
    )
    import_house.execute(
        "update public.foods set usual_product_id = %s where id = %s",
        ("00000000-0000-4000-8000-0f0000000a01", basil),
    )
    # The plain food reads the product's numbers, not the pick's 400.
    assert await _imp_calories(import_house, "Basil") == 35


@pytest.mark.parametrize("strict", [True, False])
async def test_a_shared_measured_line_whose_food_has_no_numbers_is_a_draft_only_with_strict_macros(
    import_house: RealDb, strict: bool
) -> None:
    set_strict_macros(import_house, strict)
    result = await _imp_receive(_imp_shared_doc(("Quinoa", 100, {})))
    expected = "unverified" if strict else "verified"
    assert result.recipe.verification == expected
    assert [p.code for p in result.problems] == (
        ["ingredient_no_macros"] if strict else []
    )


async def test_a_shared_measured_line_the_copy_gives_numbers_to_is_not_a_draft_under_strict_macros(
    import_house: RealDb,
) -> None:
    set_strict_macros(import_house, True)
    result = await _imp_receive(_imp_shared_doc(("Basil", 100, {})))
    assert result.recipe.verification == "verified"
    assert result.problems == ()


async def test_a_document_with_neither_key_and_one_that_is_not_a_boolean_are_read_as_before(
    import_house: RealDb,
) -> None:
    older = _imp_shared_doc(("Basil", 5, dict(_IMP_FOUR)))
    assert "own_numbers" not in older["ingredients"][0]["food"]
    await _imp_receive(older)
    assert _imp_columns(import_house, "Basil")[0] == "manual"
    with pytest.raises(service.ShareDocumentError):
        service.validate_share_document(
            {
                **older,
                "ingredients": [
                    {
                        **older["ingredients"][0],
                        "food": {**older["ingredients"][0]["food"], "own_numbers": 0},
                    }
                ],
            }
        )


@pytest.mark.parametrize("break_it", COPY_NOT_WHOLE.values(), ids=COPY_NOT_WHOLE.keys())
async def test_a_shared_recipe_finds_no_product_while_the_copy_is_not_whole(
    import_house: RealDb, break_it: str
) -> None:
    import_house.execute(break_it)
    result = await _imp_receive(
        _imp_shared_doc(
            ("Basil", 5, {}),
            ("Eggs", 2, {}),
            ("Tea", 1, {**_IMP_FOUR, "own_numbers": False}),
        )
    )
    assert result.created == 3
    assert [_imp_columns(import_house, n)[3] for n in ("Basil", "Eggs", "Tea")] == [
        None,
        None,
        None,
    ]
    # Unknown stays unknown, never zero; numbers a sender lent stay what they were.
    assert await _imp_calories(import_house, "Basil") is None
    assert await _imp_calories(import_house, "Tea") == _IMP_FOUR["calories"]


@pytest.mark.parametrize("strict", [True, False])
async def test_a_shared_measured_line_with_no_copy_is_a_draft_only_with_strict_macros(
    import_house: RealDb, strict: bool
) -> None:
    import_house.execute(COPY_NOT_WHOLE["the sync has no state"])
    set_strict_macros(import_house, strict)
    result = await _imp_receive(_imp_shared_doc(("Basil", 5, {})))
    assert result.recipe.verification == ("unverified" if strict else "verified")
    assert [p.code for p in result.problems] == (
        ["ingredient_no_macros"] if strict else []
    )


# ---- every line an import keeps is one the check takes back, and a read never breaks

_READ_LONG = "100 g quinoa " + "q" * 2500
_UNREAD_LONG = "200g flour 100g sugar " + "x" * 2500
_ZERO_LONG = "0 g flour " + "y" * 2500
# Cut to the same 2,000 characters; one is read and found no food, the other could not
# be read (a second amount after the cut).
_CUT_ALIKE_READ = "100 g quinoa " + "q" * 2500
_CUT_ALIKE_UNREAD = "100 g quinoa " + "q" * 2000 + " 200g flour 100g sugar"


def _page_text(*lines: str) -> str:
    return "Pesto\nIngredients\n" + "\n".join(lines) + "\n1. Stir"


@pytest.mark.parametrize(
    "line",
    [_READ_LONG, _UNREAD_LONG, _ZERO_LONG],
    ids=["not found", "could not be read", "an amount of nothing"],
)
async def test_a_line_a_page_gave_is_kept_no_longer_than_the_check_takes_a_line_to_be(
    import_house: RealDb, line: str
) -> None:
    out = await _imp_web(_page_text(line))
    assert out.recipe_id is not None
    [text] = _imp_unresolved(import_house, out.recipe_id)
    assert text == line[: schemas.RESOLVED_LINE_MAX]
    assert out.unresolved_lines == (text,)
    got = await call_tool(
        OWNER,
        "verify_recipe",
        {"recipe_id": out.recipe_id, "resolved_lines": [text]},
    )
    assert not failed(got), tool_text(got)
    assert _imp_unresolved(import_house, out.recipe_id) == []


@pytest.mark.parametrize(
    "way",
    ["text pasted into the page", "a pasted caption", "a recipe website"],
)
async def test_every_way_in_keeps_a_line_no_longer_than_the_check_takes_a_line_to_be(
    import_house: RealDb, monkeypatch: pytest.MonkeyPatch, way: str
) -> None:
    if way == "text pasted into the page":
        out = await _imp_web(_page_text(_UNREAD_LONG, _READ_LONG))
    else:
        monkeypatch.setitem(
            globals(),
            "_RECIPE_LD",
            {**_RECIPE_LD, "recipeIngredient": [_UNREAD_LONG, _READ_LONG]},
        )
        out = await service.import_recipe_from_url(
            OWNER,
            household_id=HOUSEHOLD_ID,
            creator_id=OWNER_ID,
            url=(
                "https://example.com/pesto"
                if way == "a recipe website"
                else "https://www.instagram.com/p/ABC/"
            ),
            fetcher=_ImpFetcher(),
            readers={"tiktok": False, "facebook": False},
            text=None
            if way == "a recipe website"
            else _page_text(_UNREAD_LONG, _READ_LONG),
        )
    assert out.recipe_id is not None
    assert _imp_unresolved(import_house, out.recipe_id) == [
        _UNREAD_LONG[: schemas.RESOLVED_LINE_MAX],
        _READ_LONG[: schemas.RESOLVED_LINE_MAX],
    ]


@pytest.mark.parametrize(
    "lines",
    [(_CUT_ALIKE_READ, _CUT_ALIKE_UNREAD), (_CUT_ALIKE_UNREAD, _CUT_ALIKE_READ)],
    ids=["not found, then not read", "not read, then not found"],
)
async def test_two_lines_a_page_gave_that_are_cut_to_one_text_stay_two_lines_each_with_its_kind_and_read(
    import_house: RealDb, lines: tuple[str, str]
) -> None:
    out = await _imp_web(_page_text(*lines))
    assert out.recipe_id is not None
    cut = _CUT_ALIKE_READ[: schemas.RESOLVED_LINE_MAX]
    assert cut == _CUT_ALIKE_UNREAD[: schemas.RESOLVED_LINE_MAX]
    assert _imp_unresolved(import_house, out.recipe_id) == [cut, cut]
    found_first = lines[0] == _CUT_ALIKE_READ
    kinds = ["not_found", None] if found_first else [None, "not_found"]
    messages = [_not_found(cut), _unreadable(cut)]
    if not found_first:
        messages.reverse()
    for _ in range(2):
        # as made, then after a check, which reads the stored lines again
        stored = _imp_stored(import_house, out.recipe_id)
        assert [p.get("reason") for p in stored if p["code"] == "unresolved_lines"] == (
            kinds
        )
        reads = [p for p in stored if p.get("reason") == "not_found"]
        assert [(p["amount"], p["unit"]) for p in reads] == [(100, "g")]
        assert reads[0]["name"].startswith("quinoa qqq")
        assert [
            p.message for p in out.problems if p.code == "unresolved_lines"
        ] == messages
        assert await _imp_messages(out.recipe_id) == messages


def _stored_problem(**over: Any) -> dict[str, Any]:
    row: dict[str, Any] = {
        "code": "unresolved_lines",
        "message": "m",
        "ingredientId": None,
        "line": "100 g quinoa",
        "reason": "not_found",
        "name": "quinoa",
        **over,
    }
    return {k: v for k, v in row.items() if v is not _GONE}


_GONE: Any = object()


def _import_row(*problems: dict[str, Any], lines: list[Any] | None = None) -> Any:
    return service.import_from_row(
        {
            "recipe_id": "r",
            "household_id": "h",
            "source_kind": "text",
            "imported_at": "2026-01-01T00:00:00Z",
            "problems": list(problems),
            "unresolved_lines": lines or [],
        }
    )


@pytest.mark.parametrize(
    ("amount", "read"),
    [
        (100, 100.0),
        (0.5, 0.5),
        (10**400, None),
        (-(10**400), None),
        (True, None),
        (False, None),
        ("100", None),
        (float("inf"), None),
        (float("nan"), None),
        ([1], None),
        (None, None),
    ],
    ids=[
        "a number",
        "a fraction",
        "an integer too large for a float",
        "a negative one",
        "a boolean",
        "false",
        "text",
        "an infinity",
        "not a number",
        "a list",
        "none",
    ],
)
def test_a_stored_amount_is_read_as_a_finite_number_or_as_none(
    amount: Any, read: float | None
) -> None:
    [problem] = _import_row(_stored_problem(amount=amount)).problems
    assert problem.read == service.LineRead(name="quinoa", amount=read)


def test_a_stored_line_that_is_a_number_too_large_for_a_float_reads_as_javascript_does() -> (
    None
):
    imported = _import_row(
        _stored_problem(line=10**400, ingredientId=-(10**400)), lines=[10**400]
    )
    [problem] = imported.problems
    assert (problem.line, problem.ingredient_id) == ("Infinity", "-Infinity")
    assert imported.unresolved_lines == ("Infinity",)


@pytest.mark.parametrize(
    "over",
    [
        {"reason": _GONE},
        {"reason": "other"},
        {"reason": None},
        {"reason": _GONE, "amount": 5, "unit": "g", "note": "rinsed"},
        {"name": 5},
        {"name": None},
        {"name": _GONE},
    ],
    ids=[
        "no reason",
        "another reason",
        "a reason of none",
        "no reason, with a read's keys",
        "a name that is a number",
        "a name of none",
        "no name",
    ],
)
def test_a_stored_problem_that_is_not_a_line_not_found_with_a_name_has_no_read(
    over: dict[str, Any],
) -> None:
    [problem] = _import_row(_stored_problem(**over)).problems
    assert problem.read is None


def test_a_read_is_stored_with_only_the_keys_it_has() -> None:
    only_a_name = service.not_found_problem("quinoa", service.LineRead("quinoa"))
    assert service.problem_to_json(only_a_name) == {
        "code": "unresolved_lines",
        "message": _not_found("quinoa"),
        "ingredientId": None,
        "line": "quinoa",
        "reason": "not_found",
        "name": "quinoa",
    }
    whole = service.not_found_problem(
        "100 g quinoa, rinsed", service.LineRead("quinoa", 100, "g", "rinsed")
    )
    assert service.problem_to_json(whole) == {
        "code": "unresolved_lines",
        "message": _not_found("100 g quinoa, rinsed"),
        "ingredientId": None,
        "line": "100 g quinoa, rinsed",
        "reason": "not_found",
        "name": "quinoa",
        "amount": 100,
        "unit": "g",
        "note": "rinsed",
    }


@pytest.mark.parametrize("stored", [10**400, -(10**400)], ids=["above", "below"])
async def test_a_stored_amount_too_large_for_a_float_breaks_no_read_of_the_draft(
    import_house: RealDb, stored: int
) -> None:
    made = await _imp_text(service.ImportLine("Quinoa", 100, "g"))
    rows = _imp_stored(import_house, made.recipe.id)
    for row in rows:
        if row["code"] == "unresolved_lines":
            row["amount"] = stored
    import_house.execute(
        "update public.recipe_imports set problems = %s::jsonb where recipe_id = %s",
        (json.dumps(rows), made.recipe.id),
    )
    for tool, args in (
        ("get_recipe", {"id": made.recipe.id}),
        ("verify_recipe", {"recipe_id": made.recipe.id}),
    ):
        got = await call_tool(OWNER, tool, args)
        assert not failed(got), tool_text(got)
    assert await _imp_messages(made.recipe.id) == [_not_found("100 g Quinoa")]


def test_an_agent_s_line_is_made_of_the_white_space_javascript_knows() -> None:
    # U+0085 and U+001C are white space to Python but not to JavaScript, U+FEFF the
    # other way round: the text is what the JavaScript server made of the line.
    line = service.ImportLine("a\u0085b\u001cc\ufeffd", 100, "g")
    assert service.import_line_text(line) == "100 g a\u0085b\u001cc d"
    # And at its ends: ``trim`` takes U+FEFF off them and leaves U+0085 and U+001C,
    # which Python's ``strip`` would take off as well.
    ends = service.ImportLine("\ufeff\u0085a\u001c\ufeff", 100, "g")
    assert service.import_line_text(ends) == "100 g \u0085a\u001c"


def test_an_agent_s_line_is_cut_after_its_note_is_added() -> None:
    line = service.ImportLine("n" * 1990, 100, "g", "x" * 50)
    text = service.import_line_text(line)
    assert text == ("100 g " + "n" * 1990 + ", " + "x" * 50)[:2000]
    assert len(text) == schemas.RESOLVED_LINE_MAX
    assert text.endswith(", xx")


# ---- an import with ``strict-macros`` off and on
#
# One grid on a real Postgres: the switch (off, on) by the copy of Open Food Facts
# (loaded, empty) by every way in (an agent's text import, the same with ``new_food``, a
# web page and a pasted caption) by the order the lines come in. Each case asserts which
# food every line stands on and where its numbers come from, which lines were not found
# and how the problem says it, whether the check lets the draft be saved, and that no
# food is left that no line uses.
#
# The rule:
#
# 1. the household's food by the line's name;
# 2. else a new plain food that holds the Open Food Facts pick for that name, when the
#    copy has one;
# 3. else, with the switch off, a new plain food without numbers; with it on, a measured
#    line has no food and stays in the draft as the words it came in (a line with no
#    amount always gets a food, whatever ``new_food`` says).
#
# With the switch on the order of the lines never matters. With it off, plain foods are
# made in the order of the lines, as an import always made them.

# What ``seed_import_copy`` gives its first row of each ingredient: the pick's calories.
_SW_BASIL_CALORIES = 400.0
_SW_EGGS_CALORIES = 100.0
# Two products of eggs are too few for a pick: Eggs is only the household's own food.
_SW_COPIES: dict[str, dict[str, list[tuple[str, str]]]] = {
    "loaded": {"en:basil": BASIL_ROWS, "en:egg": EGG_ROWS[:2]},
    "empty": {},
}
_SW_FOUR_MACROS = (
    "update public.foods set calories = 100, protein_g = 1, carbs_g = 1, fat_g = 1, "
    "nutrition_source = 'manual' "
)


@dataclass(frozen=True, slots=True)
class _SwLine:
    """One line of the recipe, as an agent gives it and as a page writes it."""

    key: str
    name: str
    amount: float | None
    unit: str | None
    note: str | None

    @property
    def text(self) -> str:
        if self.amount is None:
            return f"{self.name}, {self.note}"
        number = int(self.amount)
        # A count has no unit in the words ("2 Eggs"): the import reads it as "each".
        return (
            f"{number} {self.name}"
            if self.unit == "each"
            else (f"{number} {self.unit} {self.name}")
        )

    @property
    def not_found_message(self) -> str:
        return f'"{self.text}" was not found. Pick a food for it, or add one.'


_SW_EGGS = _SwLine("eggs", "Eggs", 2, "each", None)
_SW_BASIL = _SwLine("basil", "Basil", 1, "cup", None)
_SW_QUINOA = _SwLine("quinoa", "Quinoa", 100, "g", None)
_SW_QUINOA_TO_TASTE = _SwLine("quinoa to taste", "Quinoa", None, None, "to taste")
_SW_MILLET = _SwLine("millet", "Millet", 1, "cup", None)
_SW_MILLET_FORM = _SwLine(
    "chopped millet to taste", "chopped Millet", None, None, "to taste"
)
# A household food; a name with a pick; a name with none (measured); the same name to
# taste; and two forms of one name (the wider one measured, the narrower to taste).
_SW_LINES = (
    _SW_EGGS,
    _SW_BASIL,
    _SW_QUINOA,
    _SW_QUINOA_TO_TASTE,
    _SW_MILLET,
    _SW_MILLET_FORM,
)

# A line's food as ``(name, Open Food Facts code it holds)``, or ``None``: no food.
_SwStands = tuple[str, str | None] | None


def _sw_expected_foods(strict: bool, copy: str, order: str) -> dict[str, _SwStands]:
    """What the rule says each line stands on."""
    has_pick = copy == "loaded"
    return {
        "eggs": ("eggs", None),
        "basil": ("basil", BASIL_CODE if has_pick else None)
        if has_pick or not strict
        else None,
        "quinoa": None if strict else ("quinoa", None),
        "quinoa to taste": ("quinoa", None),
        "millet": None if strict else ("millet", None),
        # Off, the prepared form stands on the narrower name's food when that line came
        # first, else each makes its own; on, the measured line has none of its own and
        # the other line makes the food it is.
        "chopped millet to taste": ("chopped millet", None)
        if strict or order == "reversed"
        else ("millet", None),
    }


def _sw_expected_calories(food: tuple[str, str | None]) -> float | None:
    """The numbers a food reads: the household's own (Eggs), the product it holds, or
    none."""
    name, code = food
    if name == "eggs":
        return _SW_EGGS_CALORIES
    return _SW_BASIL_CALORIES if code == BASIL_CODE else None


# ---- the ways in


def _sw_jsonld(lines: Sequence[_SwLine]) -> str:
    return (
        '<script type="application/ld+json">'
        + json.dumps(
            {
                "@context": "https://schema.org",
                "@type": "Recipe",
                "name": "Grain bowl",
                "recipeYield": "2 servings",
                "recipeIngredient": [w.text for w in lines],
                "recipeInstructions": [{"@type": "HowToStep", "text": "1. Stir"}],
            }
        )
        + "</script>"
    )


class _SwPage(safe_fetch.SafeFetcher):
    """A fetcher that answers every address with one page."""

    def __init__(self, body: str) -> None:
        super().__init__()
        self._body = body

    async def robots_allows(self, url: str) -> bool:
        return True

    async def fetch_page(self, url: str, **_: Any) -> safe_fetch.FetchOutcome:
        return safe_fetch.FetchOk(url, 200, "text/html", self._body)


@dataclass(frozen=True, slots=True)
class _SwMade:
    recipe_id: str
    problems: tuple[service.Problem, ...]


async def _sw_make(entry: str, lines: Sequence[_SwLine]) -> _SwMade:
    """The draft of these lines, imported the way ``entry`` says."""
    if entry in ("agent", "agent with new_food"):
        made = await service.import_recipe_from_text(
            OWNER,
            household_id=HOUSEHOLD_ID,
            creator_id=OWNER_ID,
            text="pasted",
            name="Grain bowl",
            lines=[
                service.ImportLine(
                    w.name,
                    w.amount,
                    w.unit,
                    w.note,
                    new_food=True if entry == "agent with new_food" else None,
                )
                for w in lines
            ],
            instructions="1. Stir",
            instructions_given=True,
            on_similar="create",
        )
        return _SwMade(made.recipe.id, tuple(made.problems))
    if entry == "page":
        outcome = await service.import_recipe_from_url(
            OWNER,
            household_id=HOUSEHOLD_ID,
            creator_id=OWNER_ID,
            url="https://grid.example/recipe",
            fetcher=_SwPage(_sw_jsonld(lines)),
            readers={"tiktok": True, "facebook": False},
        )
    else:
        caption = "Grain bowl\nIngredients\n" + "\n".join(w.text for w in lines)
        outcome = await service.import_recipe_from_url(
            OWNER,
            household_id=HOUSEHOLD_ID,
            creator_id=OWNER_ID,
            url="https://www.instagram.com/p/GRID/",
            fetcher=_SwPage(""),
            readers={"tiktok": True, "facebook": False},
            text=caption + "\nSteps\n1. Stir",
        )
    assert outcome.recipe_id is not None, outcome.status
    return _SwMade(outcome.recipe_id, outcome.problems)


# ---- what a draft holds


def _sw_stands_on(
    real: RealDb, recipe_id: str
) -> list[tuple[str, str | None, Any, Any, Any]]:
    """The recipe's lines as ``(food, its product code, amount, unit, note)``, by line
    order."""
    return [
        (str(name).lower(), code, amount, unit, note)
        for name, code, amount, unit, note in real.rows(
            "select f.name, f.fallback_off_code, i.amount, i.unit, i.note "
            "from public.recipe_ingredients i join public.foods f on f.id = i.food_id "
            "where i.recipe_id = %s order by i.sort_order",
            (recipe_id,),
        )
    ]


def _sw_foods_used(real: RealDb, recipe_id: str) -> tuple[set[str], set[str]]:
    """The household's food ids, and the ones this recipe's lines stand on."""
    foods = {str(i) for (i,) in real.rows("select id from public.foods")}
    used = {
        str(i)
        for (i,) in real.rows(
            "select food_id from public.recipe_ingredients where recipe_id = %s",
            (recipe_id,),
        )
    }
    return foods, used


async def _sw_calories(real: RealDb) -> dict[str, float | None]:
    """What each food reads, by lowercased name (``effective_foods_by_ids``)."""
    rows = {
        str(i): str(n).lower()
        for i, n in real.rows("select id, name from public.foods")
    }
    async with run(OWNER) as tx:
        got = await foods_service.effective_foods_by_ids(
            FoodsStore(tx), HOUSEHOLD_ID, list(rows)
        )
    return {rows[i]: eff.food.calories for i, eff in got.items()}


async def _sw_import_row(recipe_id: str) -> service.RecipeImport:
    row = await service.Db(OWNER).get_import(HOUSEHOLD_ID, recipe_id)
    assert row is not None
    return row


async def _sw_settle(real: RealDb, recipe_id: str, want: _SwLine) -> None:
    """A person gives a not-found line a food (one with numbers), and takes the line
    out of the draft's unresolved lines."""
    await household_has_foods(want.name)
    real.execute(
        _SW_FOUR_MACROS + "where household_id = %s and name = %s",
        (HOUSEHOLD_ID, want.name),
    )
    food_id = str(
        real.scalar(
            "select id from public.foods where household_id = %s and name = %s",
            (HOUSEHOLD_ID, want.name),
        )
    )
    db = service.Db(OWNER)
    await service.add_ingredient_by_id(
        db, HOUSEHOLD_ID, recipe_id, food_id, amount=want.amount, unit=want.unit
    )
    _, _, removed = await service.resolve_unresolved_lines(
        db, HOUSEHOLD_ID, recipe_id, [want.text]
    )
    assert removed == 1


async def _sw_save(recipe_id: str) -> tuple[bool, list[str]]:
    saved, _, problems, _ = await service.save_recipe_draft(
        service.Db(OWNER), HOUSEHOLD_ID, recipe_id
    )
    return saved, [p.code for p in problems]


def _sw_house(real: RealDb, copy: str, strict: bool) -> None:
    """A household with one food of its own (Eggs, with numbers), a copy of Open Food
    Facts and the switch."""
    seed_household(real)
    seed_import_copy(real, _SW_COPIES[copy])
    set_strict_macros(real, strict)


async def _sw_household_eggs(real: RealDb) -> None:
    await household_has_foods("Eggs")
    real.execute(_SW_FOUR_MACROS + "where name = 'Eggs'")


# ---- the grid


@pytest.mark.parametrize("order", ["given", "reversed"])
@pytest.mark.parametrize("entry", ["agent", "agent with new_food", "page", "caption"])
@pytest.mark.parametrize("copy", ["loaded", "empty"])
@pytest.mark.parametrize("strict", [False, True], ids=["off", "on"])
async def test_each_line_stands_on_the_food_the_rule_gives_it_with_the_switch_off_and_on(
    real_db: RealDb, strict: bool, copy: str, entry: str, order: str
) -> None:
    _sw_house(real_db, copy, strict)
    await _sw_household_eggs(real_db)
    lines = _SW_LINES if order == "given" else _SW_LINES[::-1]
    made = await _sw_make(entry, lines)
    stands = _sw_expected_foods(strict, copy, order)

    # Which food each line stands on, and the product it holds.
    placed = [w for w in lines if stands[w.key] is not None]
    assert [(f, c) for f, c, *_ in _sw_stands_on(real_db, made.recipe_id)] == [
        stands[w.key] for w in placed
    ]
    assert [(a, u, n) for *_, a, u, n in _sw_stands_on(real_db, made.recipe_id)] == [
        (w.amount, w.unit, w.note) for w in placed
    ]

    # Where the numbers come from: the household's own food, the pick, or nothing.
    got = await _sw_calories(real_db)
    assert got == {
        food[0]: _sw_expected_calories(food)
        for food in {s for s in stands.values() if s is not None}
    }

    # Which lines were not found, and how the draft says it.
    lost = [w for w in lines if stands[w.key] is None]
    row = await _sw_import_row(made.recipe_id)
    assert list(row.unresolved_lines) == [w.text for w in lost]
    assert [(p.code, p.message, p.reason, p.line) for p in made.problems] == [
        ("unresolved_lines", w.not_found_message, "not_found", w.text) for w in lost
    ]
    # REST says what each was read as; a tool's answer carries neither that nor the
    # reason (its message says it).
    rest = service.problems_wire(made.problems, with_reason=True)
    assert [
        (p["reason"], p["name"], p["amount"], p["unit"], p.get("note")) for p in rest
    ] == [("not_found", w.name, w.amount, w.unit, w.note) for w in lost]
    tool = service.problems_wire(made.problems)
    assert all(set(p) == {"code", "message", "ingredient_id", "line"} for p in tool)

    # No food is left that no line stands on.
    foods, used = _sw_foods_used(real_db, made.recipe_id)
    assert foods == used

    # The check: off, the draft is saved at once; on, a line not found refuses it until
    # it has a food.
    if not strict:
        assert made.problems == ()
        assert await _sw_save(made.recipe_id) == (True, [])
        return
    assert lost
    assert await _sw_save(made.recipe_id) == (False, ["unresolved_lines"] * len(lost))
    for w in lost:
        await _sw_settle(real_db, made.recipe_id, w)
    assert await _sw_save(made.recipe_id) == (True, [])
    foods, used = _sw_foods_used(real_db, made.recipe_id)
    assert foods == used


@pytest.mark.parametrize("entry", ["agent", "caption"])
@pytest.mark.parametrize(
    ("plurals", "names", "made_as"),
    [
        # A measured line and one to taste, in this order: the foods made, by line.
        (False, ("All-purpose flour", "all purpose flour"), ("All-purpose flour",) * 2),
        (False, ("all purpose flour", "All-purpose flour"), ("all purpose flour",) * 2),
        (False, ("chopped Millet", "Millet"), ("chopped Millet", "Millet")),
        (False, ("Millet", "chopped Millet"), ("Millet", "Millet")),
        (False, ("Tomatoes", "tomato"), ("Tomatoes", "tomato")),
        (True, ("Tomatoes", "tomato"), ("Tomatoes", "Tomatoes")),
        (True, ("tomato", "Tomatoes"), ("tomato", "tomato")),
    ],
)
async def test_with_the_switch_off_plain_foods_are_named_and_made_in_the_order_of_the_lines(
    real_db: RealDb,
    entry: str,
    plurals: bool,
    names: tuple[str, str],
    made_as: tuple[str, str],
) -> None:
    _sw_house(real_db, "empty", False)
    real_db.execute("update public.households set plurals_same_food = %s", (plurals,))
    made = await _sw_make(
        entry,
        (
            _SwLine("measured", names[0], 1, "cup", None),
            _SwLine("to taste", names[1], None, None, "to taste"),
        ),
    )
    assert made.problems == ()
    assert [
        name
        for (name,) in real_db.rows(
            "select f.name from public.recipe_ingredients i "
            "join public.foods f on f.id = i.food_id "
            "where i.recipe_id = %s order by i.sort_order",
            (made.recipe_id,),
        )
    ] == list(made_as)
    foods, used = _sw_foods_used(real_db, made.recipe_id)
    assert foods == used


@pytest.mark.parametrize("names", [("Basils", "Basil"), ("Basil", "Basils")])
async def test_the_first_line_s_spelling_names_the_food_that_holds_a_pick(
    real_db: RealDb, names: tuple[str, str]
) -> None:
    _sw_house(real_db, "loaded", False)
    real_db.execute("update public.households set plurals_same_food = true")
    await _sw_make(
        "agent",
        (
            _SwLine("measured", names[0], 1, "cup", None),
            _SwLine("to taste", names[1], None, None, "to taste"),
        ),
    )
    assert real_db.rows("select name, fallback_off_code from public.foods") == [
        (names[0], BASIL_CODE)
    ]


@pytest.mark.parametrize("entry", ["agent", "page", "caption"])
async def test_a_waiting_line_leaves_no_gap_and_comes_last_once_it_is_settled(
    real_db: RealDb, entry: str
) -> None:
    _sw_house(real_db, "empty", True)
    await _sw_household_eggs(real_db)
    pepper = _SwLine("pepper", "Pepper", None, None, "to taste")
    made = await _sw_make(entry, (_SW_QUINOA, _SW_EGGS, pepper))

    def numbered() -> list[tuple[str, int]]:
        return [
            (str(name), int(at))
            for name, at in real_db.rows(
                "select display_name, sort_order from public.recipe_ingredients "
                "where recipe_id = %s order by sort_order, display_name",
                (made.recipe_id,),
            )
        ]

    assert numbered() == [("Eggs", 0), ("Pepper", 1)]
    await _sw_settle(real_db, made.recipe_id, _SW_QUINOA)
    assert numbered() == [("Eggs", 0), ("Pepper", 1), ("Quinoa", 2)]


# ---- a draft keeps what the switch said when it was made


async def test_a_draft_made_with_the_switch_on_keeps_its_not_found_lines_after_it_goes_off(
    real_db: RealDb,
) -> None:
    """The lines are stored on the draft's import row, and the check reads that row:
    turning the switch off changes nothing about them (the switch only stops the check
    from asking for numbers)."""
    _sw_house(real_db, "empty", True)
    await _sw_household_eggs(real_db)
    made = await _sw_make("agent", (_SW_EGGS, _SW_QUINOA))
    row = await _sw_import_row(made.recipe_id)
    assert list(row.unresolved_lines) == [_SW_QUINOA.text]
    set_strict_macros(real_db, False)

    kept = await _sw_import_row(made.recipe_id)
    assert list(kept.unresolved_lines) == [_SW_QUINOA.text]
    db = service.Db(OWNER)
    recipe = await db.get_recipe(HOUSEHOLD_ID, made.recipe_id)
    assert recipe is not None
    shown = await service.problems_to_show(
        db,
        HOUSEHOLD_ID,
        recipe,
        await db.list_ingredients(HOUSEHOLD_ID, made.recipe_id),
        kept,
    )
    assert [(p.code, p.message, p.reason) for p in shown] == [
        ("unresolved_lines", _SW_QUINOA.not_found_message, "not_found")
    ]
    assert shown[0].read == service.LineRead("Quinoa", 100.0, "g", None)
    assert await _sw_save(made.recipe_id) == (False, ["unresolved_lines"])
    # No food was made for it, and it still has none after the switch went off.
    assert [f for f, *_ in _sw_stands_on(real_db, made.recipe_id)] == ["eggs"]
    await _sw_settle(real_db, made.recipe_id, _SW_QUINOA)
    assert await _sw_save(made.recipe_id) == (True, [])


async def test_a_draft_made_with_the_switch_off_is_held_to_the_numbers_check_once_it_goes_on(
    real_db: RealDb,
) -> None:
    """A draft made with the switch off holds a plain food without numbers for its
    measured line and no unresolved line. It is not rewritten when the switch goes on:
    it is checked as any draft is (``verify_loaded_recipe``), and its measured line is
    refused as short of numbers until its food has them. A line with no amount is left
    alone either way."""
    _sw_house(real_db, "empty", False)
    await _sw_household_eggs(real_db)
    salt = _SwLine("salt", "Salt", None, None, "to taste")
    made = await _sw_make("agent", (_SW_EGGS, _SW_QUINOA, salt))
    assert _sw_stands_on(real_db, made.recipe_id) == [
        ("eggs", None, 2.0, "each", None),
        ("quinoa", None, 100.0, "g", None),
        ("salt", None, None, None, "to taste"),
    ]
    assert list((await _sw_import_row(made.recipe_id)).unresolved_lines) == []

    set_strict_macros(real_db, True)
    assert await _sw_save(made.recipe_id) == (False, ["ingredient_no_macros"])
    # The draft is as it was made: the line still stands on its food, none is lost.
    assert [f for f, *_ in _sw_stands_on(real_db, made.recipe_id)] == [
        "eggs",
        "quinoa",
        "salt",
    ]
    assert list((await _sw_import_row(made.recipe_id)).unresolved_lines) == []

    real_db.execute(_SW_FOUR_MACROS + "where name = 'Quinoa'")
    assert await _sw_save(made.recipe_id) == (True, [])


# ---- settling a line that was not found: the numbers of its food, and one line at a time


def _fill_numbers(real: RealDb, *names: str) -> None:
    for name in names:
        real.execute(
            "update public.foods set calories = 130, protein_g = 2.7, carbs_g = 28, "
            "fat_g = 0.3, nutrition_source = 'manual' where name = %s",
            (name,),
        )


def _imp_food_id(real: RealDb, name: str) -> str:
    return str(real.scalar("select id from public.foods where name = %s", (name,)))


async def _settle(recipe_id: str, **over: Any) -> Ingredient:
    """A person's settling of ``100 g Quinoa`` (the route's call)."""
    args: dict[str, Any] = {
        "food_id": None,
        "name": None,
        "amount": 100,
        "unit": "g",
        "on_similar": "create",
        "check_numbers": True,
        "macros": None,
    }
    args.update(over)
    return await service.resolve_line_as_ingredient(
        OWNER, HOUSEHOLD_ID, recipe_id, "100 g Quinoa", **args
    )


def _macros() -> Any:
    from foodable_api.domains.foods.service import MacroInput

    return MacroInput(**FLOUR_MACROS)


async def _flag_draft(real: RealDb, strict: bool) -> str:
    """The draft whose ``100 g Quinoa`` was not found, with ``strict-macros`` as asked
    now (it was on when the draft was made) and the foods the draft holds whole."""
    recipe_id = await _imp_draft(real)
    _fill_numbers(real, "Eggs")
    set_strict_macros(real, strict)
    return recipe_id


@pytest.mark.parametrize("strict", [True, False])
async def test_a_not_found_line_is_settled_by_a_food_with_its_numbers(
    import_house: RealDb, strict: bool
) -> None:
    recipe_id = await _flag_draft(import_house, strict)
    await household_has_foods("Quinoa")
    _fill_numbers(import_house, "Quinoa")
    added = await _settle(recipe_id, food_id=_imp_food_id(import_house, "Quinoa"))
    assert added.display_name == "Quinoa"
    assert _imp_unresolved(import_house, recipe_id) == []
    assert (await _imp_save(recipe_id))[0]


async def _imp_save(recipe_id: str) -> tuple[bool, list[str]]:
    saved, _, problems, _ = await service.save_recipe_draft(
        service.Db(OWNER), HOUSEHOLD_ID, recipe_id
    )
    return saved, [p.code for p in problems]


@pytest.mark.parametrize("pick", ["a short food", "a new name"])
async def test_a_not_found_line_settled_without_numbers_is_refused_and_nothing_is_written(
    import_house: RealDb, pick: str
) -> None:
    recipe_id = await _flag_draft(import_house, True)
    over: dict[str, Any] = {"name": "Quinoa"}
    if pick == "a short food":
        await household_has_foods("Quinoa")
        over = {"food_id": _imp_food_id(import_house, "Quinoa")}
    before = table_state(import_house)
    with pytest.raises(ApiError) as refused:
        await _settle(recipe_id, **over)
    assert refused.value.code == Code.needs_macros
    assert refused.value.ext["missing"] == FOUR
    after = table_state(import_house)
    assert after == before
    assert _imp_unresolved(import_house, recipe_id) == ["100 g Quinoa"]
    assert [
        i.display_name
        for i in await service.Db(OWNER).list_ingredients(HOUSEHOLD_ID, recipe_id)
    ] == ["Eggs"]
    assert import_house.scalar(
        "select count(*) from public.foods where name = 'Quinoa'"
    ) == (1 if pick == "a short food" else 0)


@pytest.mark.parametrize("pick", ["a short food", "a new name"])
async def test_a_not_found_line_is_settled_without_numbers_once_the_flag_is_off(
    import_house: RealDb, pick: str
) -> None:
    recipe_id = await _flag_draft(import_house, False)
    over: dict[str, Any] = {"name": "Quinoa"}
    if pick == "a short food":
        await household_has_foods("Quinoa")
        over = {"food_id": _imp_food_id(import_house, "Quinoa")}
    added = await _settle(recipe_id, **over)
    assert added.food_id is not None
    assert numbers(import_house, added.food_id) == (None, None, None, None, None)
    assert _imp_unresolved(import_house, recipe_id) == []


@pytest.mark.parametrize("strict", [True, False])
@pytest.mark.parametrize("pick", ["a short food", "a new name"])
async def test_a_not_found_line_settled_with_macros_saves_them_on_the_food(
    import_house: RealDb, strict: bool, pick: str
) -> None:
    recipe_id = await _flag_draft(import_house, strict)
    over: dict[str, Any] = {"name": "Quinoa"}
    if pick == "a short food":
        await household_has_foods("Quinoa")
        over = {"food_id": _imp_food_id(import_house, "Quinoa")}
    added = await _settle(recipe_id, macros=_macros(), **over)
    assert added.food_id is not None
    assert numbers(import_house, added.food_id) == (364, 10, 76, 1, "manual")
    assert _imp_unresolved(import_house, recipe_id) == []
    assert (await _imp_save(recipe_id))[0]


@pytest.mark.parametrize("strict", [True, False])
async def test_a_not_found_line_with_no_amount_is_settled_like_a_to_taste_line(
    import_house: RealDb, strict: bool
) -> None:
    """A line with no amount is not checked for numbers, as in an ingredient add."""
    recipe_id = await _flag_draft(import_house, strict)
    added = await _settle(recipe_id, name="Quinoa", amount=None, unit=None)
    assert (added.quantity, added.note) == (None, "to taste")
    assert added.food_id is not None
    assert numbers(import_house, added.food_id) == (None, None, None, None, None)
    assert _imp_unresolved(import_house, recipe_id) == []


async def _twin_draft(
    real: RealDb, strict: bool, reads: tuple[Any, Any] | None = None
) -> tuple[str, list[service.Problem]]:
    """The draft with ``100 g Quinoa`` twice in its unresolved lines, each with its own
    recorded problem (by default both not found, read differently)."""
    recipe_id = await _flag_draft(real, strict)
    first, second = reads or (
        service.not_found_problem(
            "100 g Quinoa", service.LineRead("quinoa", 100, "g", "rinsed")
        ),
        service.not_found_problem(
            "100 g Quinoa", service.LineRead("quinoa grain", 100, "g")
        ),
    )
    real.execute(
        "update public.recipe_imports set unresolved_lines = %s::jsonb, "
        "problems = %s::jsonb where recipe_id = %s",
        (
            json.dumps(["100 g Quinoa", "100 g Quinoa"]),
            json.dumps([service.problem_to_json(p) for p in (first, second)]),
            recipe_id,
        ),
    )
    return recipe_id, [first, second]


def _stored_for_quinoa(real: RealDb, recipe_id: str) -> list[dict[str, Any]]:
    return [p for p in _imp_stored(real, recipe_id) if p["line"] == "100 g Quinoa"]


@pytest.mark.parametrize("strict", [True, False])
@pytest.mark.parametrize("how", ["resolve", "drop"])
async def test_settling_or_dropping_one_of_two_equal_lines_leaves_the_other(
    import_house: RealDb, strict: bool, how: str
) -> None:
    recipe_id, _ = await _twin_draft(import_house, strict)
    await household_has_foods("Quinoa")
    _fill_numbers(import_house, "Quinoa")
    quinoa = _imp_food_id(import_house, "Quinoa")

    async def settle_one() -> None:
        if how == "resolve":
            await _settle(recipe_id, food_id=quinoa)
        else:
            await service.resolve_unresolved_lines(
                service.Db(OWNER), HOUSEHOLD_ID, recipe_id, ["100 g Quinoa"], one=True
            )

    await settle_one()
    assert _imp_unresolved(import_house, recipe_id) == ["100 g Quinoa"]
    assert await _imp_save(recipe_id) == (False, ["unresolved_lines"])
    await settle_one()
    assert _imp_unresolved(import_house, recipe_id) == []
    assert (await _imp_save(recipe_id))[0]


@pytest.mark.parametrize("strict", [True, False])
@pytest.mark.parametrize("how", ["resolve", "drop"])
@pytest.mark.parametrize("kinds", ["both found", "first read", "second read"])
async def test_the_line_that_stays_keeps_its_own_read_and_kind(
    import_house: RealDb, strict: bool, how: str, kinds: str
) -> None:
    unreadable = service.unreadable_problem("100 g Quinoa")
    found = service.not_found_problem(
        "100 g Quinoa", service.LineRead("quinoa", 100, "g", "rinsed")
    )
    other = service.not_found_problem(
        "100 g Quinoa", service.LineRead("quinoa grain", 100, "g")
    )
    reads = {
        "both found": (found, other),
        "first read": (found, unreadable),
        "second read": (unreadable, other),
    }[kinds]
    recipe_id, (_, second) = await _twin_draft(import_house, strict, reads)
    await household_has_foods("Quinoa")
    _fill_numbers(import_house, "Quinoa")
    if how == "resolve":
        await _settle(recipe_id, food_id=_imp_food_id(import_house, "Quinoa"))
    else:
        await service.resolve_unresolved_lines(
            service.Db(OWNER), HOUSEHOLD_ID, recipe_id, ["100 g Quinoa"], one=True
        )
    assert _imp_unresolved(import_house, recipe_id) == ["100 g Quinoa"]
    assert _stored_for_quinoa(import_house, recipe_id) == [
        service.problem_to_json(second)
    ]


async def test_an_agent_clears_every_line_with_the_text_and_a_second_call_changes_nothing(
    import_house: RealDb,
) -> None:
    recipe_id, _ = await _twin_draft(import_house, True)
    _fill_numbers(import_house, "Eggs")
    args = {"recipe_id": recipe_id, "resolved_lines": ["100 g Quinoa"]}
    first = await call_tool(OWNER, "verify_recipe", args)
    assert not failed(first), tool_text(first)
    assert _imp_unresolved(import_house, recipe_id) == []
    assert _stored_for_quinoa(import_house, recipe_id) == []
    assert [
        p
        for p in first["structuredContent"]["problems"]
        if p["code"] == "unresolved_lines"
    ] == []
    before = table_state(import_house)
    second = await call_tool(OWNER, "verify_recipe", args)
    assert not failed(second), tool_text(second)
    assert second["structuredContent"] == first["structuredContent"]
    assert table_state(import_house) == before


async def test_a_line_already_settled_is_still_told_so_and_a_missing_drop_is_quiet(
    import_house: RealDb,
) -> None:
    recipe_id = await _flag_draft(import_house, True)
    with pytest.raises(
        service.RecipeInputError, match=r"^That line is already handled\.$"
    ):
        await service.resolve_line_as_ingredient(
            OWNER,
            HOUSEHOLD_ID,
            recipe_id,
            "5 g basil",
            food_id=None,
            name="Basil",
            amount=5,
            unit="g",
            on_similar="create",
            check_numbers=True,
        )
    before = table_state(import_house)
    _, _, removed = await service.resolve_unresolved_lines(
        service.Db(OWNER), HOUSEHOLD_ID, recipe_id, ["5 g basil"], one=True
    )
    assert removed == 0
    assert table_state(import_house) == before


async def test_macros_on_a_settled_line_need_the_right_to_edit_foods_and_the_flag_refuses_over_http(
    import_house: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    from foodable_api.core import permissions

    recipe_id = await _flag_draft(import_house, True)
    again = await _flag_draft(import_house, True)
    path = api(f"/recipes/{recipe_id}/unresolved-lines/resolve")
    token = await signed_in(MEMBER_ID)
    body = {"line": "100 g Quinoa", "name": "Quinoa", "amount": 100, "unit": "g"}
    before = table_state(import_house)
    refused = await call(import_house, "POST", path, body, token)
    assert (refused.status_code, refused.json()["code"]) == (400, "needs_macros")
    assert table_state(import_house) == before
    saved = await call(
        import_house, "POST", path, {**body, "macros": FLOUR_MACROS}, token
    )
    assert saved.status_code == 201, saved.text
    assert _imp_unresolved(import_house, recipe_id) == []
    monkeypatch.setattr(
        permissions,
        "ROLE_ACTIONS",
        {
            role: tuple(a for a in actions if a != "food.edit")
            for role, actions in permissions.ROLE_ACTIONS.items()
        },
    )
    before = table_state(import_house)
    denied = await call(
        import_house,
        "POST",
        api(f"/recipes/{again}/unresolved-lines/resolve"),
        {**body, "macros": FLOUR_MACROS},
        token,
    )
    assert (denied.status_code, denied.json()["code"]) == (403, "forbidden")
    assert table_state(import_house) == before


EGG_PRODUCT = "00000000-0000-4000-8000-060000000051"


@pytest.mark.parametrize(
    ("grams_first", "still_missing"),
    [(True, Quantity(1, "each")), (False, Quantity(100, "g"))],
    ids=["the grams need is first", "the each need is first"],
)
async def test_one_grocery_line_is_spent_once_across_a_food_s_grams_and_each_needs(
    week: RealDb, grams_first: bool, still_missing: Quantity
) -> None:
    """Plain Eggs has no weight per piece, its product weighs 100 g a piece. The meals
    need 200 g and 2 each; the list holds 3 of the product (300 g). The soonest meal
    takes its share, the other gets what is left: the read, the tool's preview and add,
    and the notice say the same, and the list ends holding the need and no more."""
    week.execute("update public.foods set grams_per_each = null where id = %s", (EGGS,))
    week.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "default_unit, generic_food_id, grams_per_each) values (%s, %s, 'food', "
        "'Egg carton', 'egg carton', 'each', %s, 100)",
        (EGG_PRODUCT, HH, EGGS),
    )
    grams, each = (200, "g"), (2, "each")
    first, second = (grams, each) if grams_first else (each, grams)
    await _a_meal_needing(EGGS, *first, in_days=1, name="Soon")
    day = await _a_meal_needing(EGGS, *second, in_days=2, name="Later")
    await _list_by_hand(EGG_PRODUCT, 3, "each")
    window = {"from": plan_day(1), "to": day}

    reading = await service.missing_reading(OWNER, HH, plan_day(1), day)
    assert [ln.missing for ln in reading.lines] == [still_missing]
    wire = (still_missing.amount, still_missing.unit)
    preview = await call_tool(
        OWNER, "add_missing_to_groceries", {**window, "preview": True}
    )
    assert not failed(preview), tool_text(preview)
    assert [
        (m["amount"], m["unit"]) for m in preview["structuredContent"]["missing"]
    ] == [wire]

    async def notice_amounts() -> list[str]:
        found = await service.open_plan_notices(OWNER, HH, plan_day(0), "UTC")
        return [str(n.params["amounts"]) for n in found]

    assert await notice_amounts() == [f"{number_to_string(wire[0])} {wire[1]}"]

    added = await call_tool(OWNER, "add_missing_to_groceries", window)
    assert not failed(added), tool_text(added)
    assert [(a["amount"], a["unit"]) for a in added["structuredContent"]["added"]] == [
        wire
    ]
    assert added["structuredContent"]["on_list"] == []
    again = await call_tool(OWNER, "add_missing_to_groceries", window)
    assert again["structuredContent"]["added"] == []
    assert [row[:3] for row in _listed(week)] == [
        ("Egg carton", 3, "each"),
        ("Eggs", *wire),
    ]
    assert (await service.missing_reading(OWNER, HH, plan_day(1), day)).lines == []
    assert await notice_amounts() == []


@pytest.mark.parametrize("seed", range(200))
def test_the_read_nets_a_family_s_list_as_the_oracle_does(seed: int) -> None:
    rng = random.Random(  # noqa: S311 - a seeded sweep, not secrets
        seed
    )
    household = random_household(rng)
    want = oracle(*household)
    got = code_answer(*household)
    assert [(round(a, 6), u, k) for a, u, k in got] == want, household


def test_the_missing_list_sweep_meets_the_cases_it_is_for() -> None:
    """The seeds hold lines the list covers wholly, partly and not at all, and two
    kinds of unit in one family."""
    seen: set[str] = set()
    for seed in range(200):
        household = random_household(
            random.Random(  # noqa: S311 - a seeded sweep, not secrets
                seed
            )
        )
        before = code_answer(household[0], household[1], household[2], household[3], [])
        after = code_answer(*household)
        if len(before) == 2:
            seen.add("two units")
        if len(after) < len(before):
            seen.add("covered wholly")
        if [x[0] for x in after] != [x[0] for x in before] and len(after) == len(
            before
        ):
            seen.add("covered partly")
    assert seen == {"two units", "covered wholly", "covered partly"}


# --- The sheet after a Log ------------------------------------------------------
#
# Every ingredient of what was just logged, and where each one stands
# (``missing_reading(..., with_rows=True)`` and ``GET /missing-foods`` with a
# ``recipe_id``). The rows' amounts have their own rounding, the count's stays as it
# is, and a to-taste food is missing only when nothing at home or on the list holds it.


async def _sheet_recipe(
    name: str, *lines: tuple[str, float | None, str | None], portions: float = 1
) -> str:
    db = service.Db(OWNER)
    made = await service.create_recipe(
        db, household_id=HH, creator_id=ALICE, name=name, yield_portions=portions
    )
    for food_id, amount, unit in lines:
        await service.add_ingredient_by_id(
            db, HH, made.id, food_id, amount=amount, unit=unit
        )
    return made.id


async def _sheet_log(
    recipe_id: str,
    day: int = 1,
    *,
    key: str | None = None,
    members: Sequence[str] = (ALICE,),
    portions: float = 1,
    through: int | None = None,
) -> None:
    args: dict[str, Any] = {
        "recipe_id": recipe_id,
        "date": plan_day(day),
        "meal_type": "dinner",
        "member_ids": list(members),
        "portions": portions,
    }
    if through is not None:
        args["through"] = plan_day(through)
    if key is not None:
        args["idempotency_key"] = key
    done = await call_tool(OWNER, "log_recipe_for_people", args)
    assert not failed(done), tool_text(done)


async def _sheet_stock(food_id: str, amount: float, unit: str) -> None:
    await kitchen.apply_movement(
        OWNER,
        kitchen.MovementInput(
            household_id=HH,
            food_id=food_id,
            delta=amount,
            unit=unit,
            reason="adjust",
            location_id=FRIDGE,
        ),
    )


async def _sheet_reading(
    recipe_id: str,
    first: int = 1,
    last: int | None = None,
    *,
    key: str | None = None,
) -> MissingReading:
    return await service.missing_reading(
        OWNER,
        HH,
        plan_day(first),
        plan_day(first if last is None else last),
        None,
        recipe_id,
        log_key=key,
        with_rows=True,
    )


def _sheet_row(reading: MissingReading, food_id: str) -> IngredientRow:
    (found,) = [r for r in reading.rows if r.food_id == food_id]
    return found


def _sheet_quantities(
    quantities: Sequence[service.Quantity],
) -> list[tuple[float, str]]:
    return [(q.amount, q.unit) for q in quantities]


async def _sheet_list_flour(amount: float, unit: str, *, checked: bool = False) -> None:
    added = await kitchen.add_line(
        OWNER,
        HH,
        kind="food",
        food_id=FLOUR,
        amount=amount,
        unit=unit,
        store_id=STORE,
    )
    if checked:
        await kitchen.check_line(OWNER, HH, added.line.id, True)


# ---- the rounding of a row


async def test_three_quarters_of_a_cup_reads_0_8_and_a_line_of_that_leaves_nothing_missing(
    week: RealDb,
) -> None:
    rid = await _sheet_recipe("Pancakes", (FLOUR, 0.75, "cup"))
    await _sheet_log(rid)
    row = _sheet_row(await _sheet_reading(rid), FLOUR)
    assert (row.amount, row.unit, row.state, row.ticked) == (
        0.8,
        "cup",
        "missing",
        True,
    )
    await _sheet_list_flour(0.8, "cup")
    after = await _sheet_reading(rid)
    assert after.lines == []
    row = _sheet_row(after, FLOUR)
    assert (row.state, row.ticked) == ("on_list", False)
    assert _sheet_quantities(row.listed) == [(0.8, "cup")]


async def test_forty_grams_beside_a_recipe_that_needs_a_kilo_reads_0_04_kg(
    week: RealDb,
) -> None:
    kilo = await _sheet_recipe("Bread", (FLOUR, 1, "kg"))
    small = await _sheet_recipe("Dusting", (FLOUR, 40, "g"))
    await _sheet_logs_in_order(week, kilo, small)
    row = _sheet_row(await _sheet_reading(small), FLOUR)
    assert (row.amount, row.unit, row.state, row.ticked) == (
        0.04,
        "kg",
        "missing",
        True,
    )


async def _sheet_logs_in_order(real: RealDb, first: str, second: str) -> None:
    """Both logged tomorrow, ``first`` with the lower meal id: the meals are read in
    id order and the first meal's unit is the one a food's need is counted in."""
    for _ in range(60):
        await _sheet_log(first, key="first")
        await _sheet_log(second, key="second")
        ids = dict(
            real.rows(
                "select split_part(idempotency_key, ':', 1), id::text "
                "from public.meals where idempotency_key is not null"
            )
        )
        if ids["first"] < ids["second"]:
            return
        real.execute("delete from public.meals")
    raise AssertionError("could not order the meals")


async def test_a_quarter_teaspoon_in_a_recipe_for_eight_shows_three_decimals(
    week: RealDb,
) -> None:
    await _sheet_stock(MILK, 500, "ml")
    rid = await _sheet_recipe("Spiced", (MILK, 0.25, "tsp"), portions=8)
    await _sheet_log(rid)
    reading = await _sheet_reading(rid)
    row = _sheet_row(reading, MILK)
    assert (row.amount, row.unit, row.state, row.ticked) == (
        0.031,
        "tsp",
        "enough",
        False,
    )
    assert reading.lines == []


async def test_a_row_that_is_not_missing_and_rounds_to_nothing_has_no_amount(
    week: RealDb,
) -> None:
    await _sheet_stock(MILK, 500, "ml")
    rid = await _sheet_recipe("Hint", (MILK, 0.0004, "tsp"))
    await _sheet_log(rid)
    row = _sheet_row(await _sheet_reading(rid), MILK)
    assert (row.amount, row.unit, row.state) == (None, None, "enough")


async def test_a_row_is_capped_at_what_this_recipe_needs(week: RealDb) -> None:
    mine = await _sheet_recipe("Small", (FLOUR, 100, "g"))
    other = await _sheet_recipe("Huge", (FLOUR, 5000, "g"))
    await _sheet_log(mine, key="mine")
    await _sheet_log(other, key="other")
    reading = await _sheet_reading(mine)
    row = _sheet_row(reading, FLOUR)
    assert (row.amount, row.unit, row.state) == (100, "g", "missing")
    # The count itself still says what the day's meals are short of together.
    assert [ln.missing.amount for ln in reading.lines if ln.missing] == [5100]


# ---- the five states


async def test_a_food_that_is_short_is_missing_and_ticked_beside_what_is_listed(
    week: RealDb,
) -> None:
    rid = await _sheet_recipe("Loaf", (FLOUR, 300, "g"))
    await _sheet_log(rid)
    await _sheet_list_flour(100, "g")
    reading = await _sheet_reading(rid)
    row = _sheet_row(reading, FLOUR)
    assert (row.state, row.ticked, row.amount, row.unit) == ("missing", True, 200, "g")
    assert _sheet_quantities(row.listed) == [(100, "g")]
    assert len(reading.lines) == 1


async def test_a_food_the_list_covers_is_on_the_list(week: RealDb) -> None:
    await _sheet_stock(FLOUR, 50, "g")
    rid = await _sheet_recipe("Loaf", (FLOUR, 300, "g"))
    await _sheet_log(rid)
    await _sheet_list_flour(300, "g")
    row = _sheet_row(await _sheet_reading(rid), FLOUR)
    assert (row.state, row.ticked, row.amount, row.unit) == ("on_list", False, 300, "g")
    assert _sheet_quantities(row.listed) == [(300, "g")]
    assert _sheet_quantities(row.have) == [(50, "g")]


async def test_a_food_the_fridge_covers_is_enough(week: RealDb) -> None:
    await _sheet_stock(FLOUR, 500, "g")
    rid = await _sheet_recipe("Loaf", (FLOUR, 300, "g"))
    await _sheet_log(rid)
    row = _sheet_row(await _sheet_reading(rid), FLOUR)
    assert (row.state, row.ticked, row.amount) == ("enough", False, 300)
    assert _sheet_quantities(row.have) == [(500, "g")]


async def test_some_is_stock_that_is_too_little_or_cannot_be_compared(
    week: RealDb,
) -> None:
    """Past days make nothing missing, so what is at home is told as it is: 40 ml
    against 100 ml, and 500 g of flour against cups (flour has no density)."""
    await _sheet_stock(MILK, 40, "ml")
    await _sheet_stock(FLOUR, 500, "g")
    rid = await _sheet_recipe("Batter", (MILK, 100, "ml"), (FLOUR, 2, "cup"))
    await _sheet_log(rid, -1)
    reading = await _sheet_reading(rid, -1)
    milk, flour = _sheet_row(reading, MILK), _sheet_row(reading, FLOUR)
    assert (milk.state, milk.ticked, milk.amount) == ("some", False, 100)
    assert _sheet_quantities(milk.have) == [(40, "ml")]
    assert (flour.state, flour.amount, flour.unit) == ("some", 2, "cup")
    assert _sheet_quantities(flour.have) == [(500, "g")]


async def test_none_is_nothing_at_home_and_nothing_to_add(week: RealDb) -> None:
    rid = await _sheet_recipe("Batter", (MILK, 100, "ml"))
    await _sheet_log(rid, -1)
    row = _sheet_row(await _sheet_reading(rid, -1), MILK)
    assert (row.state, row.ticked, row.have, row.listed) == ("none", False, (), ())


async def test_the_states_are_tried_in_order(week: RealDb) -> None:
    """Missing wins over on the list, on the list over enough."""
    await _sheet_stock(FLOUR, 500, "g")
    await _sheet_stock(MILK, 500, "ml")
    rid = await _sheet_recipe("Both", (FLOUR, 800, "g"), (MILK, 100, "ml"))
    await _sheet_log(rid)
    await _sheet_list_flour(100, "g")
    added = await kitchen.add_line(
        OWNER, HH, kind="food", food_id=MILK, amount=1, unit="l", store_id=STORE
    )
    assert added.line.id
    reading = await _sheet_reading(rid)
    assert _sheet_row(reading, FLOUR).state == "missing"
    assert _sheet_row(reading, MILK).state == "on_list"


async def test_a_past_day_and_a_cooked_meal_still_come_as_rows_none_missing(
    week: RealDb,
) -> None:
    rid = await _sheet_recipe("Loaf", (FLOUR, 300, "g"))
    await _sheet_log(rid, -2)
    past = await _sheet_reading(rid, -2, -2)
    assert past.reason == "past"
    assert past.lines == []
    assert [(r.food_id, r.ticked, r.state) for r in past.rows] == [
        (FLOUR, False, "none")
    ]
    await _sheet_stock(FLOUR, 1000, "g")
    await _sheet_log(rid, 0, key="today")
    cooked = await call_route(
        week,
        ALICE,
        "POST",
        f"/recipes/{rid}/cook",
        {"total_portions": 1, "meal_type": "dinner"},
    )
    assert cooked.status_code == 200, cooked.text
    reading = await _sheet_reading(rid, 0, 0)
    assert reading.lines == []
    assert [(r.food_id, r.ticked) for r in reading.rows] == [(FLOUR, False)]
    assert all(r.state != "missing" for r in reading.rows)


async def test_two_recipes_that_share_the_last_eggs_both_show_them_missing(
    week: RealDb,
) -> None:
    await _sheet_stock(EGGS, 1, "each")
    first = await _sheet_recipe("Omelette", (EGGS, 1, "each"))
    second = await _sheet_recipe("Custard", (EGGS, 1, "each"))
    await _sheet_log(first, key="one")
    await _sheet_log(second, key="two")
    for rid in (first, second):
        row = _sheet_row(await _sheet_reading(rid), EGGS)
        assert (row.state, row.ticked, row.amount, row.unit) == (
            "missing",
            True,
            1,
            "each",
        )


async def test_a_food_missing_beside_a_product_that_knows_its_density_is_still_missing(
    week: RealDb,
) -> None:
    """The plain food has no density and its product has one: the count adds the cup of
    one recipe to the grams of the other through the product's, and each recipe's row
    says missing as the count does."""
    product = "00000000-0000-4000-8000-060000000f02"
    week.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "default_unit, generic_food_id, grams_per_ml) values "
        "(%s, %s, 'food', 'Strong flour', 'strong flour', 'g', %s, 0.6)",
        (product, HOUSEHOLD_ID, FLOUR),
    )
    plain = await _sheet_recipe("Pancakes", (FLOUR, 1, "cup"))
    branded = await _sheet_recipe("Bread", (product, 500, "g"))
    for first, second in ((plain, branded), (branded, plain)):
        week.execute("delete from public.meals")
        await _sheet_logs_in_order(week, first, second)
        for rid in (plain, branded):
            reading = await _sheet_reading(rid)
            assert len(reading.lines) == 1
            (row,) = reading.rows
            assert (row.state, row.ticked) == ("missing", True)


# ---- one row to a food, and what is summed into it


async def test_two_lines_of_one_food_make_one_row_in_the_first_lines_unit(
    week: RealDb,
) -> None:
    rid = await _sheet_recipe("Dough", (FLOUR, 200, "g"), (FLOUR, 1, "kg"))
    await _sheet_log(rid)
    row = _sheet_row(await _sheet_reading(rid), FLOUR)
    assert (row.amount, row.unit) == (1200, "g")


async def test_units_that_do_not_convert_make_a_row_each(week: RealDb) -> None:
    rid = await _sheet_recipe("Dough", (FLOUR, 1, "cup"), (FLOUR, 100, "g"))
    await _sheet_log(rid)
    reading = await _sheet_reading(rid)
    assert sorted((r.unit, r.amount) for r in reading.rows if r.food_id == FLOUR) == [
        ("cup", 1),
        ("g", 100),
    ]
    assert len(reading.lines) == 2


async def test_days_and_people_are_summed_each_person_with_their_own_version(
    week: RealDb,
) -> None:
    db = service.Db(OWNER)
    rid = await _sheet_recipe("Loaf", (FLOUR, 100, "g"))
    (line,) = await db.list_ingredients(HH, rid)
    await service.set_recipe_variant(
        db,
        household_id=HH,
        recipe_id=rid,
        user_id=MEMBER_ID,
        action="amount",
        ingredient_id=line.id,
        amount=200,
        unit="g",
    )
    await _sheet_log(rid, 1, members=(ALICE, MEMBER_ID), through=3)
    row = _sheet_row(await _sheet_reading(rid, 1, 3), FLOUR)
    assert (row.amount, row.unit, row.state) == (900, "g", "missing")


# ---- to taste


async def test_a_to_taste_food_is_missing_only_when_nothing_holds_it(
    week: RealDb,
) -> None:
    rid = await _sheet_recipe("Soup", (SALT, None, None))
    await _sheet_log(rid)
    row = _sheet_row(await _sheet_reading(rid), SALT)
    assert (row.state, row.ticked, row.amount, row.unit) == (
        "missing",
        True,
        None,
        None,
    )
    await kitchen.add_line(
        OWNER, HH, kind="food", food_id=SALT, amount=1, unit="g", store_id=STORE
    )
    listed = await _sheet_reading(rid)
    assert listed.lines == []
    assert (_sheet_row(listed, SALT).state, _sheet_row(listed, SALT).ticked) == (
        "on_list",
        False,
    )


async def test_a_checked_off_line_does_not_list_a_to_taste_food_for_the_count_only(
    week: RealDb,
) -> None:
    """The count and the sheet say missing; the agent's add and the notices keep
    reading a checked line as the food being listed."""
    rid = await _sheet_recipe("Soup", (SALT, None, None))
    await _sheet_log(rid)
    added = await kitchen.add_line(
        OWNER, HH, kind="food", food_id=SALT, amount=1, unit="g", store_id=STORE
    )
    await kitchen.check_line(OWNER, HH, added.line.id, True)
    reading = await _sheet_reading(rid)
    assert [ln.food_id for ln in reading.lines] == [SALT]
    assert _sheet_row(reading, SALT).state == "missing"
    # The agent's add: the checked line counts as listed, so nothing is added.
    result = await service.add_missing_to_groceries(OWNER, HH, reading.needs)
    assert result.added == []
    assert [existing.food_id for _, existing in result.on_list] == [SALT]
    # The notice: nothing is offered for a food a line lists, checked or not.
    async with service.Db(OWNER).tx() as tx:
        listed = await service.foods.list_foods(service.FoodsStore(tx), HH)
        grocery = await kitchen.list_lines(tx, HH)
    notices = service.plan_missing_notices(
        missing=reading.needs,
        lines=grocery,
        foods_by_id=service.own_weights_of(listed),
        today=plan_day(0),
    )
    assert notices == []


# ---- the log key


async def _sheet_two_logs(week: RealDb, key_a: str = "a", key_b: str = "b") -> str:
    await _sheet_stock(FLOUR, 5000, "g")
    rid = await _sheet_recipe("Loaf", (FLOUR, 100, "g"), (MILK, 50, "ml"))
    await _sheet_log(rid, key=key_a)
    await _sheet_log(rid, key=key_b, portions=3)
    return rid


async def test_a_log_key_gives_the_rows_of_that_log_and_what_the_day_is_missing(
    week: RealDb,
) -> None:
    rid = await _sheet_two_logs(week)
    for key, flour in (("a", 100), ("b", 300)):
        reading = await _sheet_reading(rid, key=key)
        assert _sheet_row(reading, FLOUR).amount == flour
        assert _sheet_row(reading, FLOUR).state == "enough"
        # The milk none is at home for is missing for both logs together.
        assert (_sheet_row(reading, MILK).state, _sheet_row(reading, MILK).amount) == (
            "missing",
            200,
        )


@pytest.mark.parametrize(
    "key", [None, "zzz", "a:b:c"], ids=["no key", "no match", "extra"]
)
async def test_no_log_key_or_one_that_matches_nothing_reads_all_the_recipes_meals(
    week: RealDb, key: str | None
) -> None:
    rid = await _sheet_two_logs(week)
    assert _sheet_row(await _sheet_reading(rid, key=key), FLOUR).amount == 400


async def test_a_log_key_matches_exactly_whatever_characters_it_holds(
    week: RealDb,
) -> None:
    """``a`` must not match ``a:b``, and ``_`` and ``%`` are not wildcards."""
    await _sheet_stock(FLOUR, 5000, "g")
    rid = await _sheet_recipe("Loaf", (FLOUR, 100, "g"))
    await _sheet_log(rid, key="a", portions=1)
    await _sheet_log(rid, key="a:b", portions=2)
    await _sheet_log(rid, key="k_1", portions=3)
    await _sheet_log(rid, key="kx1", portions=4)
    await _sheet_log(rid, key="p%", portions=5)
    await _sheet_log(rid, key="pq", portions=6)
    amounts = {
        key: _sheet_row(await _sheet_reading(rid, key=key), FLOUR).amount
        for key in ("a", "a:b", "k_1", "kx1", "p%", "pq")
    }
    assert amounts == {
        "a": 100,
        "a:b": 200,
        "k_1": 300,
        "kx1": 400,
        "p%": 500,
        "pq": 600,
    }


async def test_a_log_key_over_two_hundred_characters_is_refused(week: RealDb) -> None:
    rid = await _sheet_two_logs(week)
    with pytest.raises(ApiError):
        await _sheet_reading(rid, key="k" * 201)


# ---- the work it takes


async def test_the_rows_cost_the_same_statements_for_one_ingredient_and_for_ten(
    week: RealDb,
) -> None:
    extra = [str(uuid.uuid4()) for _ in range(9)]
    for index, food_id in enumerate(extra):
        week.execute(
            "insert into public.foods (id, household_id, kind, name, normalized_name, "
            "default_unit) values (%s, %s, 'food', %s, %s, 'g')",
            (food_id, HH, f"Spice {index}", f"spice {index}"),
        )
    one = await _sheet_recipe("One", (FLOUR, 100, "g"))
    ten = await _sheet_recipe("Ten", (FLOUR, 100, "g"), *[(f, 10, "g") for f in extra])
    counts: list[int] = []
    for rid in (one, ten):
        week.execute("delete from public.meals")
        await _sheet_log(rid, key="sheet")
        with recorded_statements() as seen:
            reading = await _sheet_reading(rid, key=None)
        assert reading.rows
        counts.append(len(seen))
    assert counts[0] > 0
    assert counts[0] == counts[1]


# ---- over HTTP


async def test_the_missing_foods_route_sends_the_rows_only_for_a_recipe(
    week: RealDb,
) -> None:
    await _sheet_stock(MILK, 500, "ml")
    rid = await _sheet_recipe("Loaf", (FLOUR, 300, "g"), (MILK, 100, "ml"))
    await _sheet_log(rid, key="sheet")
    window = f"from={plan_day(1)}&to={plan_day(1)}"
    got = await call_route(
        week, ALICE, "GET", f"/missing-foods?{window}&recipe_id={rid}&log_key=sheet"
    )
    assert got.status_code == 200, got.text
    body = got.json()
    assert body["missing_count"] == 1
    assert {i["display_name"]: i for i in body["ingredients"]} == {
        "Flour": {
            "food_id": FLOUR,
            "display_name": "Flour",
            "amount": 300,
            "unit": "g",
            "state": "missing",
            "ticked": True,
            "listed": [],
            "have": [],
        },
        "Milk": {
            "food_id": MILK,
            "display_name": "Milk",
            "amount": 100,
            "unit": "ml",
            "state": "enough",
            "ticked": False,
            "listed": [],
            "have": [{"amount": 500, "unit": "ml"}],
        },
    }
    plain = await call_route(week, ALICE, "GET", f"/missing-foods?{window}")
    assert plain.status_code == 200, plain.text
    assert plain.json()["ingredients"] == []
    assert [m["display_name"] for m in plain.json()["missing"]] == ["Flour"]


async def test_a_recipe_that_is_not_the_households_is_not_found(week: RealDb) -> None:
    got = await call_route(
        week,
        ALICE,
        "GET",
        f"/missing-foods?from={plan_day(1)}&to={plan_day(1)}&recipe_id={uuid.uuid4()}",
    )
    assert got.status_code == 404, got.text


async def test_a_food_missing_in_two_units_is_one_missing_food(week: RealDb) -> None:
    """``missing_count`` counts foods: flour by the cup and by the gram is two rows
    and one food."""
    rid = await _sheet_recipe("Dough", (FLOUR, 1, "cup"), (FLOUR, 100, "g"))
    await _sheet_log(rid)
    got = await call_route(
        week,
        ALICE,
        "GET",
        f"/missing-foods?from={plan_day(1)}&to={plan_day(1)}&recipe_id={rid}",
    )
    assert got.status_code == 200, got.text
    assert got.json()["missing_count"] == 1
    assert len(got.json()["ingredients"]) == 2


# --- The add from the sheet ------------------------------------------------------
#
# ``POST /missing-foods/grocery`` with ``picks``: what a person ticked goes on the
# list, once, whatever the day, the fridge or the list says (``add_logged_to_groceries``).

_GRO_READ = "/missing-foods"
_GRO_PATH = "/missing-foods/grocery"


def _pick(
    food_id: str,
    amount: float | None = None,
    unit: str | None = None,
    more: bool = False,
) -> dict[str, Any]:
    return {"food_id": food_id, "amount": amount, "unit": unit, "more": more}


def _gro_body(
    recipe_id: str,
    picks: Sequence[dict[str, Any]],
    key: str | None = "K",
    day: int = 1,
    last: int | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "from": plan_day(day),
        "to": plan_day(day if last is None else last),
        "recipe_id": recipe_id,
        "picks": list(picks),
    }
    if key is not None:
        body["submit_key"] = key
    return body


async def _gro_send(
    real: RealDb,
    recipe_id: str,
    picks: Sequence[dict[str, Any]],
    key: str | None = "K",
    day: int = 1,
    last: int | None = None,
) -> Any:
    return await call_route(
        real, ALICE, "POST", _GRO_PATH, _gro_body(recipe_id, picks, key, day, last)
    )


async def _gro_answer(
    real: RealDb,
    recipe_id: str,
    picks: Sequence[dict[str, Any]],
    key: str | None = "K",
    day: int = 1,
    last: int | None = None,
) -> dict[str, Any]:
    got = await _gro_send(real, recipe_id, picks, key, day, last)
    assert got.status_code == 200, got.text
    return got.json()


def _gro_lines(real: RealDb, food_id: str = FLOUR) -> list[tuple[float, str, bool]]:
    return [
        (row[0], row[1], row[2])
        for row in real.rows(
            "select amount::float8, unit, checked from public.grocery_lines "
            "where food_id = %s order by created_at, id",
            (food_id,),
        )
    ]


def _gro_keys(real: RealDb) -> list[str]:
    return [
        row[0]
        for row in real.rows(
            "select submit_key from public.grocery_add_keys order by submit_key"
        )
    ]


def _gro_foods(rows: Sequence[dict[str, Any]]) -> list[str]:
    return [r["food_id"] for r in rows]


# ---- the rounding of a raised line


@pytest.mark.parametrize("value", [2.007, 2.011, 2.015, 2.0, 0.3, 8.0, 0.001, 123.456])
def test_a_value_already_on_a_thousandth_stays(value: float) -> None:
    assert service.ceil_thousandth(value) == value
    # The noise a float sum leaves is not an amount.
    assert service.ceil_thousandth(value + 1e-10) == value
    assert service.ceil_thousandth(value - 1e-10) == value


@pytest.mark.parametrize(
    ("value", "want"),
    [(0.1 + 0.2, 0.3), (4.0 + 4.0, 8.0), (2 + 0.0104, 2.011), (2.0001, 2.001)],
)
def test_a_raised_amount_is_rounded_up_at_the_third_decimal(
    value: float, want: float
) -> None:
    assert service.ceil_thousandth(value) == want


async def test_a_tenth_and_two_tenths_make_three_tenths_and_cups_add_up(
    week: RealDb,
) -> None:
    rid = await _sheet_recipe("Loaf", (FLOUR, 200, "g"))
    await _sheet_log(rid)
    await _sheet_list_flour(0.1, "kg")
    answer = await _gro_answer(week, rid, [_pick(FLOUR, 200, "g", True)])
    assert _gro_lines(week) == [(0.3, "kg", False)]
    assert [r["amount"] for r in answer["raised"]] == [0.3]
    week.execute("delete from public.grocery_lines")
    await _sheet_list_flour(4, "cup")
    await _gro_answer(week, rid, [_pick(FLOUR, 4, "cup", True)], key="K2")
    assert _gro_lines(week) == [(8, "cup", False)]


async def test_ten_point_four_grams_on_a_two_kilo_line_makes_2_011_kg(
    week: RealDb,
) -> None:
    rid = await _sheet_recipe("Loaf", (FLOUR, 10.4, "g"))
    await _sheet_log(rid)
    await _sheet_list_flour(2, "kg")
    await _gro_answer(week, rid, [_pick(FLOUR, 10.4, "g", True)])
    assert _gro_lines(week) == [(2.011, "kg", False)]


async def test_sixty_grams_missing_of_a_food_listed_in_tablespoons_is_covered_after(
    week: RealDb,
) -> None:
    """Grams put onto tablespoons can fall just short of what the count converts back
    to grams: the line goes up by thousandths until the count says nothing is missing."""
    rid = await _sheet_recipe("Soup", (MILK, 60, "g"))
    await _sheet_log(rid)
    added = await kitchen.add_line(
        OWNER, HH, kind="food", food_id=MILK, amount=1, unit="tbsp", store_id=STORE
    )
    reading = await _sheet_reading(rid)
    row = _sheet_row(reading, MILK)
    assert (row.state, row.unit) == ("missing", "g")
    await _gro_answer(week, rid, [_pick(MILK, row.amount, row.unit)])
    assert [ln for ln in (await _sheet_reading(rid)).lines] == []
    lines = _gro_lines(week, MILK)
    assert len(lines) == 1
    assert lines[0][1] == "tbsp"
    assert lines[0][0] > 1
    assert added.line.id in {
        r[0] for r in week.rows("select id::text from public.grocery_lines")
    }


@pytest.mark.parametrize("case", ["three quarters of a cup", "ten point four grams"])
async def test_a_small_missing_pick_beside_a_two_kilo_line_leaves_nothing_missing(
    week: RealDb, case: str
) -> None:
    if case == "three quarters of a cup":
        rid = await _sheet_recipe("Loaf", (FLOUR, 2, "kg"), (FLOUR, 0.75, "cup"))
    else:
        rid = await _sheet_recipe("Loaf", (FLOUR, 2010.4, "g"))
    await _sheet_log(rid)
    await _sheet_list_flour(2, "kg")
    rows = [r for r in (await _sheet_reading(rid)).rows if r.state == "missing"]
    (row,) = rows
    assert (row.amount, row.unit) in {(0.8, "cup"), (10.4, "g")}
    await _gro_answer(week, rid, [_pick(FLOUR, row.amount, row.unit)])
    assert (await _sheet_reading(rid)).lines == []
    if case == "ten point four grams":
        assert _gro_lines(week) == [(2.011, "kg", False)]
    else:
        assert sorted(_gro_lines(week)) == [(0.8, "cup", False), (2, "kg", False)]


async def test_two_recipes_that_share_a_food_one_needing_very_little(
    week: RealDb,
) -> None:
    small = await _sheet_recipe("Dusting", (FLOUR, 40, "g"))
    kilo = await _sheet_recipe("Bread", (FLOUR, 1, "kg"))
    await _sheet_logs_in_order(week, kilo, small)
    row = _sheet_row(await _sheet_reading(small), FLOUR)
    assert (row.amount, row.unit) == (0.04, "kg")
    await _gro_answer(week, small, [_pick(FLOUR, row.amount, row.unit)])
    assert _gro_lines(week) == [(0.04, "kg", False)]
    await _gro_answer(week, kilo, [_pick(FLOUR, 1, "kg")], key="K2")
    assert _gro_lines(week) == [(1.04, "kg", False)]
    assert (await _sheet_reading(small)).lines == []
    assert (await _sheet_reading(kilo)).lines == []


async def test_a_plain_food_and_its_product_in_two_recipes_are_added_through_the_products_density(
    week: RealDb,
) -> None:
    """The plain food has no density and its product has one: the cup of the plain
    recipe converts through the product's, as the count does, never this recipe's own."""
    product = "00000000-0000-4000-8000-060000000f02"
    week.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "default_unit, generic_food_id, grams_per_ml) values "
        "(%s, %s, 'food', 'Strong flour', 'strong flour', 'g', %s, 0.6)",
        (product, HH, FLOUR),
    )
    plain = await _sheet_recipe("Pancakes", (FLOUR, 1, "cup"))
    branded = await _sheet_recipe("Bread", (product, 100, "g"))
    for first, second in ((plain, branded), (branded, plain)):
        week.execute("delete from public.meals")
        week.execute("delete from public.grocery_lines")
        week.execute("delete from public.grocery_add_keys")
        await _sheet_logs_in_order(week, first, second)
        await _sheet_list_flour(300, "ml")
        for number, rid in enumerate((plain, branded)):
            (row,) = (await _sheet_reading(rid)).rows
            if row.state != "missing":
                continue
            await _gro_answer(
                week, rid, [_pick(row.food_id, row.amount, row.unit)], key=f"k{number}"
            )
        # Each pick went through the density the count converts with, so the count
        # finds nothing missing for either recipe.
        for rid in (plain, branded):
            assert (await _sheet_reading(rid)).lines == []


async def test_a_missing_pick_once_added_is_never_missing_and_never_a_thousandth_too_high(
    week: RealDb,
) -> None:
    """Generated needs, list lines and units (seeded): after the add the count says
    nothing is missing, and the line is no thousandth higher than it has to be."""
    rng = random.Random(20261228)  # noqa: S311 - a seeded sample, not a secret
    week.execute("update public.foods set grams_per_ml = 0.53 where id = %s", (FLOUR,))
    units = ["g", "kg", "mg", "cup", "tbsp", "tsp", "ml", "l", "oz", "lb"]
    raised_cases = 0
    for case in range(60):
        week.execute("delete from public.grocery_lines")
        week.execute("delete from public.meals")
        week.execute("delete from public.grocery_add_keys")
        week.execute("delete from public.recipes")
        need_unit = rng.choice(units)
        line_unit = rng.choice(units)
        need = round(rng.uniform(0.2, 900), rng.choice([0, 1, 2, 3]))
        listed = round(rng.uniform(0.01, 5), rng.choice([1, 2, 3]))
        if need <= 0 or listed <= 0:
            continue
        rid = await _sheet_recipe("Gen", (FLOUR, need, need_unit))
        await _sheet_log(rid)
        await _sheet_list_flour(listed, line_unit)
        reading = await _sheet_reading(rid)
        missing = [r for r in reading.rows if r.state == "missing"]
        if not missing:
            continue
        (row,) = missing
        assert row.amount is not None
        assert row.unit is not None
        before = _gro_lines(week)
        await _gro_answer(week, rid, [_pick(FLOUR, row.amount, row.unit)])
        after_reading = await _sheet_reading(rid)
        assert after_reading.lines == [], (case, need, need_unit, listed, line_unit)
        after = _gro_lines(week)
        raised = [(a, b) for a, b in zip(before, after, strict=False) if a != b]
        if not raised:
            continue
        ((old, new),) = raised
        raised_cases += 1
        weights = service.Factors(None, 0.53)
        exact = service._exact_amount(  # pyright: ignore[reportPrivateUsage]
            row.amount, row.unit, new[1], weights, weights
        )
        assert exact is not None
        assert new[0] >= old[0] + exact - 1e-9, (case, old, new, exact)
        # One thousandth lower: either it is below what was asked for, or the count
        # would still find something missing.
        week.execute("update public.grocery_lines set amount = %s", (new[0] - 0.001,))
        lower = (await _sheet_reading(rid)).lines
        assert lower != [] or new[0] - 0.001 < old[0] + exact, (case, old, new, exact)
    assert raised_cases >= 10


# ---- the same sheet sent again


def _loaf_picks(more: bool = False) -> list[dict[str, Any]]:
    return [_pick(FLOUR, 300, "g", more)]


async def _loaf(week: RealDb) -> str:
    rid = await _sheet_recipe("Loaf", (FLOUR, 300, "g"), (MILK, 100, "ml"))
    await _sheet_log(rid)
    return rid


async def test_the_same_sheet_sent_twice_in_turn_adds_once(week: RealDb) -> None:
    rid = await _loaf(week)
    first = await _gro_answer(week, rid, _loaf_picks())
    assert (first["repeated"], first["not_added"]) == (False, [])
    assert _gro_foods(first["added"]) == [FLOUR]
    second = await _gro_answer(week, rid, _loaf_picks())
    assert second == {**first, "repeated": True}
    assert _gro_lines(week) == [(300, "g", False)]


async def test_the_same_sheet_sent_at_the_same_moment_on_two_connections_adds_once(
    week: RealDb,
) -> None:
    rid = await _loaf(week)
    picks = [service.GroceryPick(FLOUR, 300, "g", False)]
    hold = psycopg.connect(week.owner_url)
    hold.execute(
        "select pg_advisory_xact_lock(hashtextextended(%s::text, 0))",
        (service.repo.plan_lock_key("plan-missing", HH),),
    )
    try:
        # Each send runs in a context of its own: two tasks in one would share a
        # transaction.
        tasks = [
            asyncio.create_task(
                service.add_logged_to_groceries(
                    OWNER, HH, plan_day(1), plan_day(1), rid, "K", picks
                ),
                context=contextvars.copy_context(),
            )
            for _ in range(2)
        ]
        await _gro_waiting(week, 2)
        hold.commit()
    finally:
        hold.close()
    first, second = await asyncio.wait_for(asyncio.gather(*tasks), 30)
    assert sorted([first["repeated"], second["repeated"]]) == [False, True]
    assert _gro_lines(week) == [(300, "g", False)]


async def _gro_waiting(real: RealDb, count: int) -> None:
    for _ in range(600):
        waiting = real.scalar(
            "select count(*) from pg_stat_activity where datname = current_database() "
            "and wait_event_type = 'Lock'"
        )
        if waiting >= count:
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"{count} session(s) never waited for a lock")


async def test_back_then_another_food_ticked_too_adds_nothing_and_names_the_new_one(
    week: RealDb,
) -> None:
    rid = await _loaf(week)
    await _gro_answer(week, rid, _loaf_picks())
    again = await _gro_answer(week, rid, [*_loaf_picks(), _pick(MILK, 100, "ml")])
    assert again["repeated"] is True
    assert _gro_foods(again["not_added"]) == [MILK]
    assert _gro_lines(week, MILK) == []
    assert _gro_lines(week) == [(300, "g", False)]


async def test_back_then_a_different_food_only_adds_nothing_and_names_it(
    week: RealDb,
) -> None:
    rid = await _loaf(week)
    await _gro_answer(week, rid, _loaf_picks())
    again = await _gro_answer(week, rid, [_pick(MILK, 100, "ml")])
    assert again["repeated"] is True
    assert _gro_foods(again["not_added"]) == [MILK]
    assert _gro_lines(week, MILK) == []


async def test_the_same_food_in_another_unit_with_the_same_key_is_not_added(
    week: RealDb,
) -> None:
    rid = await _loaf(week)
    await _gro_answer(week, rid, _loaf_picks())
    again = await _gro_answer(week, rid, [_pick(FLOUR, 1, "cup", True)])
    assert again["repeated"] is True
    assert _gro_foods(again["not_added"]) == [FLOUR]
    assert _gro_lines(week) == [(300, "g", False)]


async def test_a_key_after_a_first_send_that_added_nothing_is_still_repeated(
    week: RealDb,
) -> None:
    await _sheet_stock(FLOUR, 500, "g")
    rid = await _loaf(week)
    first = await _gro_answer(week, rid, _loaf_picks())
    assert first["added"] == []
    assert first["raised"] == []
    assert first["on_list"] or first["skipped"]
    again = await _gro_answer(week, rid, _loaf_picks())
    assert again["repeated"] is True
    assert _gro_lines(week) == []


async def test_a_send_that_fails_for_want_of_a_store_leaves_no_key_and_no_line(
    week: RealDb,
) -> None:
    rid = await _loaf(week)
    week.execute("delete from public.grocery_stores")
    got = await _gro_send(week, rid, _loaf_picks())
    assert got.status_code == 422, got.text
    assert "Add a store first." in got.text
    assert _gro_keys(week) == []
    await kitchen.create_store(OWNER, HH, "Corner shop", None)
    again = await _gro_answer(week, rid, _loaf_picks())
    assert (again["repeated"], _gro_foods(again["added"])) == (False, [FLOUR])


async def test_a_send_that_fails_after_the_first_line_is_written_leaves_nothing(
    week: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    rid = await _loaf(week)
    picks = [
        service.GroceryPick(FLOUR, 300, "g", False),
        service.GroceryPick(MILK, 100, "ml", False),
    ]
    real_add = kitchen.add_line
    calls: list[str] = []

    async def failing(*args: Any, **kwargs: Any) -> Any:
        calls.append(kwargs["food_id"])
        if len(calls) == 2:
            raise RuntimeError("the second line fails")
        return await real_add(*args, **kwargs)

    monkeypatch.setattr(kitchen, "add_line", failing)
    with pytest.raises(RuntimeError):
        await service.add_logged_to_groceries(
            OWNER, HH, plan_day(1), plan_day(1), rid, "K", picks
        )
    monkeypatch.setattr(kitchen, "add_line", real_add)
    assert len(calls) == 2
    assert _gro_lines(week) == []
    assert _gro_lines(week, MILK) == []
    assert _gro_keys(week) == []
    again = await service.add_logged_to_groceries(
        OWNER, HH, plan_day(1), plan_day(1), rid, "K", picks
    )
    assert again["repeated"] is False
    assert len(_gro_lines(week)) == 1
    assert len(_gro_lines(week, MILK)) == 1


async def test_a_key_in_another_household_is_a_different_key_and_unreadable(
    week: RealDb,
) -> None:
    week.execute(
        "insert into public.grocery_add_keys (household_id, submit_key, answer, "
        "created_at) values (%s, 'K', '{}'::jsonb, %s)",
        (OTHER_HOUSEHOLD_ID, clock.now()),
    )
    rid = await _loaf(week)
    first = await _gro_answer(week, rid, _loaf_picks())
    assert first["repeated"] is False
    assert _gro_foods(first["added"]) == [FLOUR]
    async with run(OWNER) as tx:
        seen = await tx.rows(
            "select household_id::text as h from public.grocery_add_keys"
        )
    assert {r["h"] for r in seen} == {HH}
    assert week.scalar("select count(*) from public.grocery_add_keys") == 2


async def test_a_key_older_than_seven_days_goes_with_the_next_add_and_six_days_stays(
    week: RealDb,
) -> None:
    for name, days in (("old", 8), ("older", 30), ("six", 6)):
        week.execute(
            "insert into public.grocery_add_keys (household_id, submit_key, answer, "
            "created_at) values (%s, %s, '{}'::jsonb, %s)",
            (HH, name, clock.now() - timedelta(days=days)),
        )
    rid = await _loaf(week)
    await _gro_answer(week, rid, _loaf_picks())
    assert _gro_keys(week) == ["K", "six"]


async def test_a_new_key_with_the_same_ticks_adds_again(week: RealDb) -> None:
    rid = await _loaf(week)
    await _gro_answer(week, rid, _loaf_picks(True), key="first")
    second = await _gro_answer(week, rid, _loaf_picks(True), key="second")
    assert second["repeated"] is False
    assert _gro_lines(week) == [(600, "g", False)]
    assert [r["amount"] for r in second["raised"]] == [600]


# ---- more: true adds the amount shown, whatever holds


async def test_more_adds_the_amount_for_a_past_day(week: RealDb) -> None:
    rid = await _sheet_recipe("Loaf", (FLOUR, 300, "g"))
    await _sheet_log(rid, -1)
    answer = await _gro_answer(week, rid, [_pick(FLOUR, 300, "g", True)], day=-1)
    assert _gro_foods(answer["added"]) == [FLOUR]
    assert _gro_lines(week) == [(300, "g", False)]


async def test_more_adds_with_a_full_fridge(week: RealDb) -> None:
    await _sheet_stock(FLOUR, 5000, "g")
    rid = await _sheet_recipe("Loaf", (FLOUR, 300, "g"))
    await _sheet_log(rid)
    await _gro_answer(week, rid, [_pick(FLOUR, 300, "g", True)])
    assert _gro_lines(week) == [(300, "g", False)]


async def test_more_of_a_food_already_listed_goes_up_on_its_line(week: RealDb) -> None:
    rid = await _sheet_recipe("Loaf", (FLOUR, 300, "g"))
    await _sheet_log(rid)
    await _sheet_list_flour(200, "g")
    answer = await _gro_answer(week, rid, [_pick(FLOUR, 300, "g", True)])
    assert _gro_lines(week) == [(500, "g", False)]
    assert answer["added"] == []
    assert [r["amount"] for r in answer["raised"]] == [500]


async def test_more_of_a_food_on_a_checked_off_line_only_gets_a_new_line(
    week: RealDb,
) -> None:
    rid = await _sheet_recipe("Loaf", (FLOUR, 300, "g"))
    await _sheet_log(rid)
    await _sheet_list_flour(200, "g", checked=True)
    answer = await _gro_answer(week, rid, [_pick(FLOUR, 300, "g", True)])
    assert _gro_lines(week) == [(200, "g", True), (300, "g", False)]
    assert _gro_foods(answer["added"]) == [FLOUR]
    assert answer["raised"] == []


async def test_more_goes_onto_a_line_in_another_unit_that_converts(
    week: RealDb,
) -> None:
    rid = await _sheet_recipe("Loaf", (FLOUR, 300, "g"))
    await _sheet_log(rid)
    await _sheet_list_flour(1, "kg")
    await _gro_answer(week, rid, [_pick(FLOUR, 300, "g", True)])
    assert _gro_lines(week) == [(1.3, "kg", False)]


async def test_more_makes_a_new_line_when_the_line_does_not_convert(
    week: RealDb,
) -> None:
    rid = await _sheet_recipe("Loaf", (FLOUR, 300, "g"))
    await _sheet_log(rid)
    await _sheet_list_flour(2, "cup")
    await _gro_answer(week, rid, [_pick(FLOUR, 300, "g", True)])
    assert _gro_lines(week) == [(2, "cup", False), (300, "g", False)]


async def test_more_prefers_the_line_in_the_picks_own_unit_then_the_oldest(
    week: RealDb,
) -> None:
    rid = await _sheet_recipe("Loaf", (FLOUR, 300, "g"))
    await _sheet_log(rid)
    await _sheet_list_flour(1, "kg")
    await _sheet_list_flour(100, "g")
    await _gro_answer(week, rid, [_pick(FLOUR, 300, "g", True)])
    assert _gro_lines(week) == [(1, "kg", False), (400, "g", False)]


async def test_a_pick_with_no_amount_adds_the_usual_amount_or_one_to_taste(
    week: RealDb,
) -> None:
    rid = await _sheet_recipe("Soup", (SALT, None, None), (FLOUR, 100, "g"))
    await _sheet_log(rid)
    answer = await _gro_answer(week, rid, [_pick(SALT, None, None, True)])
    (added,) = answer["added"]
    assert (added["food_id"], added["amount"], added["note"]) == (SALT, 1, "to taste")


async def test_more_of_a_to_taste_food_already_listed_goes_up_on_its_line(
    week: RealDb,
) -> None:
    rid = await _sheet_recipe("Soup", (SALT, None, None), (FLOUR, 100, "g"))
    await _sheet_log(rid)
    await _gro_answer(week, rid, [_pick(SALT, None, None, True)], "first")
    ((_, unit, _checked),) = _gro_lines(week, SALT)
    answer = await _gro_answer(week, rid, [_pick(SALT, None, None, True)], "second")
    assert _gro_lines(week, SALT) == [(2, unit, False)]
    assert answer["added"] == []
    assert [r["amount"] for r in answer["raised"]] == [2]


async def test_more_of_a_to_taste_food_goes_up_by_its_usual_amount(
    week: RealDb,
) -> None:
    rid = await _sheet_recipe("Soup", (SALT, None, None), (FLOUR, 100, "g"))
    await _sheet_log(rid)
    week.execute(
        "update public.foods set usual_amount = 250, usual_unit = 'g' where id = %s",
        (SALT,),
    )
    await kitchen.add_line(
        OWNER, HH, kind="food", food_id=SALT, amount=1, unit="kg", store_id=STORE
    )
    answer = await _gro_answer(week, rid, [_pick(SALT, None, None, True)])
    assert _gro_lines(week, SALT) == [(1.25, "kg", False)]
    assert [r["amount"] for r in answer["raised"]] == [1.25]


async def test_an_amount_too_large_to_add_up_does_not_fail(week: RealDb) -> None:
    rid = await _sheet_recipe("Loaf", (FLOUR, 300, "g"))
    await _sheet_log(rid)
    await _sheet_list_flour(200, "g")
    got = await _gro_send(week, rid, [_pick(FLOUR, 1e306, "g", True)])
    assert got.status_code == 422, got.text
    assert _gro_lines(week) == [(200, "g", False)]


async def test_one_food_and_unit_sent_twice_in_one_sheet_adds_once(
    week: RealDb,
) -> None:
    rid = await _sheet_recipe("Loaf", (FLOUR, 300, "g"))
    await _sheet_log(rid)
    await _gro_answer(week, rid, [_pick(FLOUR, 300, "g"), _pick(FLOUR, 300, "G")])
    assert _gro_lines(week) == [(300, "g", False)]


async def test_one_food_in_two_units_that_convert_adds_what_is_missing_once(
    week: RealDb,
) -> None:
    rid = await _sheet_recipe("Loaf", (FLOUR, 300, "g"))
    await _sheet_log(rid)
    answer = await _gro_answer(
        week, rid, [_pick(FLOUR, 300, "g"), _pick(FLOUR, 10.6, "oz")]
    )
    assert _gro_lines(week) == [(300, "g", False)]
    assert answer["raised"] == []
    assert _gro_foods(answer["on_list"]) == [FLOUR]


async def test_a_plain_food_and_its_product_in_one_sheet_add_what_is_missing_once(
    week: RealDb,
) -> None:
    product = "00000000-0000-4000-8000-060000000f03"
    week.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "default_unit, generic_food_id) values (%s, %s, 'food', 'Strong flour', "
        "'strong flour', 'g', %s)",
        (product, HH, FLOUR),
    )
    rid = await _sheet_recipe("Loaf", (FLOUR, 300, "g"))
    await _sheet_log(rid)
    # Part of it first, then the product for all of it: only the rest is added.
    await _gro_answer(week, rid, [_pick(FLOUR, 100, "g"), _pick(product, 300, "g")])
    assert _gro_lines(week) == [(300, "g", False)]
    assert _gro_lines(week, product) == []


async def test_a_to_taste_food_another_recipe_measures_is_missing_and_can_be_added(
    week: RealDb,
) -> None:
    """The count makes one line of a food across the recipes, by its measured need: the
    recipe that only salts to taste still has none at home and none on the list."""
    soup = await _sheet_recipe("Soup", (SALT, None, None), (FLOUR, 100, "g"))
    bread = await _sheet_recipe("Bread", (SALT, 10, "g"))
    await _sheet_log(soup)
    await _sheet_log(bread)
    range_ = f"from={plan_day(1)}&to={plan_day(1)}&recipe_id="
    got = await call_route(week, ALICE, "GET", f"{_GRO_READ}?{range_}{soup}")
    salt = next(r for r in got.json()["ingredients"] if r["food_id"] == SALT)
    assert (salt["amount"], salt["state"], salt["ticked"]) == (None, "missing", True)
    assert got.json()["missing_count"] == 2
    # The recipe that measures it keeps its one row.
    other = await call_route(week, ALICE, "GET", f"{_GRO_READ}?{range_}{bread}")
    assert [(r["amount"], r["unit"]) for r in other.json()["ingredients"]] == [
        (10, "g")
    ]
    assert other.json()["missing_count"] == 1
    answer = await _gro_answer(week, soup, [_pick(SALT)])
    assert [(r["food_id"], r["note"]) for r in answer["added"]] == [(SALT, "to taste")]
    again = await _gro_answer(week, soup, [_pick(SALT)], "later")
    assert _gro_foods(again["on_list"]) == [SALT]
    assert len(_gro_lines(week, SALT)) == 1


async def test_what_is_still_missing_is_written_to_the_thousandth(
    week: RealDb,
) -> None:
    rid = await _sheet_recipe("Loaf", (FLOUR, 500, "g"))
    await _sheet_log(rid)
    await _gro_answer(week, rid, [_pick(FLOUR, 2, "lb")])
    assert _gro_lines(week) == [(1.103, "lb", False)]


# ---- more: false adds what is still missing, counted again under the locks


async def test_a_food_listed_since_the_sheet_was_drawn_is_not_added_again(
    week: RealDb,
) -> None:
    rid = await _sheet_recipe("Loaf", (FLOUR, 300, "g"))
    await _sheet_log(rid)
    await _sheet_list_flour(300, "g")
    answer = await _gro_answer(week, rid, [_pick(FLOUR, 300, "g")])
    assert answer["added"] == []
    assert answer["raised"] == []
    assert _gro_foods(answer["on_list"]) == [FLOUR]
    assert _gro_lines(week) == [(300, "g", False)]


async def test_a_food_bought_since_the_sheet_was_drawn_is_skipped(week: RealDb) -> None:
    rid = await _sheet_recipe("Loaf", (FLOUR, 300, "g"))
    await _sheet_log(rid)
    await _sheet_stock(FLOUR, 500, "g")
    answer = await _gro_answer(week, rid, [_pick(FLOUR, 300, "g")])
    assert answer["added"] == []
    assert _gro_lines(week) == []
    assert _gro_foods(answer["skipped"]) == [FLOUR]


async def test_a_day_that_ended_since_the_sheet_was_drawn_adds_nothing(
    week: RealDb,
) -> None:
    rid = await _sheet_recipe("Loaf", (FLOUR, 300, "g"))
    await _sheet_log(rid, -1)
    answer = await _gro_answer(week, rid, [_pick(FLOUR, 300, "g")], day=-1)
    assert answer["added"] == []
    assert _gro_lines(week) == []
    assert _gro_foods(answer["skipped"]) == [FLOUR]


async def test_a_food_partly_covered_since_adds_only_the_rest(week: RealDb) -> None:
    rid = await _sheet_recipe("Loaf", (FLOUR, 500, "g"))
    await _sheet_log(rid)
    await _sheet_list_flour(200, "g")
    answer = await _gro_answer(week, rid, [_pick(FLOUR, 500, "g")])
    assert _gro_lines(week) == [(500, "g", False)]
    assert [r["amount"] for r in answer["raised"]] == [500]


async def test_a_pick_is_matched_by_food_family_not_by_the_exact_food(
    week: RealDb,
) -> None:
    """Another recipe's meal names a product of the same food: the plain food's pick
    still finds what is missing."""
    product = "00000000-0000-4000-8000-060000000f03"
    week.execute(
        "insert into public.foods (id, household_id, kind, name, normalized_name, "
        "default_unit, generic_food_id) values (%s, %s, 'food', 'Strong flour', "
        "'strong flour', 'g', %s)",
        (product, HH, FLOUR),
    )
    plain = await _sheet_recipe("Pancakes", (FLOUR, 200, "g"))
    branded = await _sheet_recipe("Bread", (product, 100, "g"))
    await _sheet_log(plain, key="plain")
    await _sheet_log(branded, key="branded")
    answer = await _gro_answer(week, plain, [_pick(FLOUR, 200, "g")])
    assert _gro_foods(answer["added"]) == [FLOUR]
    assert _gro_lines(week) == [(200, "g", False)]


# ---- what it refuses


async def test_a_food_merged_away_is_skipped_and_the_others_are_added(
    week: RealDb,
) -> None:
    rid = await _sheet_recipe("Loaf", (FLOUR, 300, "g"), (MILK, 100, "ml"))
    await _sheet_log(rid)
    week.execute("update public.foods set archived_at = now() where id = %s", (MILK,))
    answer = await _gro_answer(
        week, rid, [_pick(FLOUR, 300, "g", True), _pick(MILK, 100, "ml", True)]
    )
    assert _gro_foods(answer["added"]) == [FLOUR]
    (skipped,) = answer["skipped"]
    assert skipped["food_id"] == MILK
    assert skipped["reason"]
    assert _gro_lines(week, MILK) == []


async def test_another_households_food_is_never_added(week: RealDb) -> None:
    rid = await _sheet_recipe("Loaf", (FLOUR, 300, "g"))
    await _sheet_log(rid)
    answer = await _gro_answer(week, rid, [_pick(FOREIGN_FOOD, 1, "g", True)])
    assert answer["added"] == []
    assert answer["raised"] == []
    assert _gro_foods(answer["skipped"]) == [FOREIGN_FOOD]
    assert week.scalar("select count(*) from public.grocery_lines") == 0


@pytest.mark.parametrize(
    "body",
    [
        pytest.param({"key": None}, id="no key"),
        pytest.param({"recipe": False}, id="no recipe"),
        pytest.param({"picks": 201}, id="over 200 picks"),
        pytest.param({"pick": _pick(FLOUR, 3, None)}, id="amount without a unit"),
        pytest.param({"pick": _pick(FLOUR, None, "g")}, id="unit without an amount"),
        pytest.param({"pick": _pick(FLOUR, 0, "g")}, id="amount of zero"),
        pytest.param({"pick": _pick(FLOUR, -2, "g")}, id="amount below zero"),
    ],
)
async def test_picks_that_are_not_valid_are_refused_and_nothing_is_written(
    week: RealDb, body: dict[str, Any]
) -> None:
    rid = await _sheet_recipe("Loaf", (FLOUR, 300, "g"))
    await _sheet_log(rid)
    request = _gro_body(rid, [_pick(FLOUR, 300, "g", True)], key=body.get("key", "K"))
    if body.get("recipe") is False:
        del request["recipe_id"]
    if "picks" in body:
        request["picks"] = [_pick(FLOUR, 1, "g", True)] * body["picks"]
    if "pick" in body:
        request["picks"] = [body["pick"]]
    got = await call_route(week, ALICE, "POST", _GRO_PATH, request)
    assert got.status_code == 422, got.text
    assert got.json()["code"] == "invalid_input"
    assert _gro_lines(week) == []
    assert _gro_keys(week) == []


async def test_a_recipe_that_is_not_the_households_is_not_found_for_the_add(
    week: RealDb,
) -> None:
    got = await call_route(
        week, ALICE, "POST", _GRO_PATH, _gro_body(str(uuid.uuid4()), [])
    )
    assert got.status_code == 404, got.text


# ---- an old page


async def test_an_old_pages_body_adds_only_what_is_missing_as_before(
    week: RealDb,
) -> None:
    rid = await _sheet_recipe("Loaf", (FLOUR, 300, "g"), (MILK, 100, "ml"))
    await _sheet_log(rid)
    await _sheet_list_flour(100, "g")
    old = {"from": plan_day(1), "to": plan_day(1)}
    got = await call_route(week, ALICE, "POST", _GRO_PATH, old)
    assert got.status_code == 200, got.text
    answer = got.json()
    assert (answer["repeated"], answer["raised"], answer["not_added"]) == (
        False,
        [],
        [],
    )
    assert sorted(_gro_foods(answer["added"])) == sorted([FLOUR, MILK])
    assert _gro_keys(week) == []
    ticked = {**old, "food_ids": [MILK]}
    week.execute("delete from public.grocery_lines")
    got = await call_route(week, ALICE, "POST", _GRO_PATH, ticked)
    assert _gro_foods(got.json()["added"]) == [MILK]


async def test_a_body_with_picks_and_food_ids_follows_the_picks(week: RealDb) -> None:
    rid = await _sheet_recipe("Loaf", (FLOUR, 300, "g"), (MILK, 100, "ml"))
    await _sheet_log(rid)
    body = {**_gro_body(rid, [_pick(FLOUR, 300, "g", True)]), "food_ids": [MILK]}
    got = await call_route(week, ALICE, "POST", _GRO_PATH, body)
    assert got.status_code == 200, got.text
    assert _gro_foods(got.json()["added"]) == [FLOUR]
    assert _gro_lines(week, MILK) == []


# ---- beside another writer, on two connections


async def _gro_hold_line(
    real: RealDb, line_id: str, amount: float
) -> psycopg.Connection[Any]:
    """A second connection that has written a line and not committed: whoever reads the
    line for update next waits for it."""
    hold = psycopg.connect(real.owner_url)
    hold.execute(
        "update public.grocery_lines set amount = %s where id = %s", (amount, line_id)
    )
    return hold


def _gro_task(work: Coroutine[Any, Any, Any]) -> asyncio.Task[Any]:
    return asyncio.create_task(work, context=contextvars.copy_context())


async def _gro_flour_line(real: RealDb, amount: float = 200) -> str:
    await _sheet_list_flour(amount, "g")
    return str(real.scalar("select id::text from public.grocery_lines"))


async def _gro_sheet_add(rid: str, food_id: str = FLOUR) -> dict[str, Any]:
    return await service.add_logged_to_groceries(
        OWNER,
        HH,
        plan_day(1),
        plan_day(1),
        rid,
        "K",
        [service.GroceryPick(food_id, 300, "g", True)],
    )


async def test_an_add_beside_a_persons_edit_reads_the_amount_that_edit_wrote(
    week: RealDb,
) -> None:
    rid = await _sheet_recipe("Loaf", (FLOUR, 300, "g"))
    await _sheet_log(rid)
    line = await _gro_flour_line(week)
    hold = await _gro_hold_line(week, line, 500)
    try:
        add = _gro_task(_gro_sheet_add(rid))
        await _gro_waiting(week, 1)
        hold.commit()
    finally:
        hold.close()
    await asyncio.wait_for(add, 30)
    assert _gro_lines(week) == [(800, "g", False)]


async def test_an_add_beside_an_agents_note_edit_loses_neither(week: RealDb) -> None:
    week.execute("update public.household_members set agents_can_delete = true")
    rid = await _sheet_recipe("Loaf", (FLOUR, 300, "g"))
    await _sheet_log(rid)
    line = await _gro_flour_line(week)
    hold = await _gro_hold_line(week, line, 500)
    try:
        add = _gro_task(_gro_sheet_add(rid))
        edit = _gro_task(
            call_kitchen_tool(OWNER, "update_grocery_line", {"id": line, "note": "x"})
        )
        await _gro_waiting(week, 2)
        hold.commit()
    finally:
        hold.close()
    done = await asyncio.wait_for(asyncio.gather(add, edit), 30)
    assert done[1].get("isError") is not True, done[1]
    assert week.rows("select amount::float8, note from public.grocery_lines") == [
        (800, "x")
    ]


async def test_an_add_beside_a_check_off_never_loses_an_amount(week: RealDb) -> None:
    rid = await _sheet_recipe("Loaf", (FLOUR, 300, "g"))
    await _sheet_log(rid)
    line = await _gro_flour_line(week)
    hold = await _gro_hold_line(week, line, 500)
    try:
        add = _gro_task(_gro_sheet_add(rid))
        check = _gro_task(kitchen.check_line(OWNER, HH, line, True))
        await _gro_waiting(week, 2)
        hold.commit()
    finally:
        hold.close()
    await asyncio.wait_for(asyncio.gather(add, check), 30)
    left = sorted(_gro_lines(week))
    assert left in (
        [(800, "g", True)],  # raised, then ticked off
        [(300, "g", False), (500, "g", True)],  # ticked off first: a new line
    ), left


async def test_an_add_beside_a_delete_of_a_line_listed_meanwhile_does_not_deadlock(
    week: RealDb,
) -> None:
    """The add waits for one line, a second line of the food is listed, and an agent
    deletes both: the delete holds the new line and waits for the first. The add takes
    the new one in order, not after the line the delete waits for."""
    week.execute("update public.household_members set agents_can_delete = true")
    rid = await _sheet_recipe("Loaf", (FLOUR, 300, "g"))
    await _sheet_log(rid)
    await _sheet_list_flour(200, "g")
    first = "ffffffff-ffff-4fff-8fff-ffffffffffff"
    meanwhile = "00000000-0000-4000-8000-00000000000a"
    week.execute("update public.grocery_lines set id = %s", (first,))
    hold = await _gro_hold_line(week, first, 500)
    try:
        add = _gro_task(_gro_sheet_add(rid))
        await _gro_waiting(week, 1)
        week.execute(
            "insert into public.grocery_lines select (jsonb_populate_record("
            "null::public.grocery_lines, to_jsonb(g) || "
            "jsonb_build_object('id', %s::text, 'amount', 50))).* "
            "from public.grocery_lines g where id = %s",
            (meanwhile, first),
        )
        delete = _gro_task(
            call_kitchen_tool(
                OWNER, "delete_grocery_lines", {"ids": [meanwhile, first]}
            )
        )
        await _gro_waiting(week, 2)
        hold.commit()
    finally:
        hold.close()
    answer, deleted = await asyncio.wait_for(asyncio.gather(add, delete), 30)
    assert deleted.get("isError") is not True, deleted
    # Both lines went first, so what was ticked got a line of its own.
    assert [r["amount"] for r in answer["added"]] == [300]
    assert _gro_lines(week) == [(300, "g", False)]


async def test_a_line_listed_after_the_locks_are_taken_is_not_raised(
    week: RealDb, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The add holds no lock on a line that lands between its locks and its read, so an
    edit of that line at the same moment would be lost: what is ticked gets a line of
    its own."""
    rid = await _sheet_recipe("Loaf", (FLOUR, 300, "g"))
    await _sheet_log(rid)
    await _sheet_list_flour(200, "g", checked=True)
    lock = kitchen.lock_for_sheet_add

    async def then_another_lists_flour(*args: Any) -> frozenset[str]:
        held = await lock(*args)
        week.execute(
            "insert into public.grocery_lines select (jsonb_populate_record("
            "null::public.grocery_lines, to_jsonb(g) || jsonb_build_object("
            "'id', gen_random_uuid(), 'amount', 50, 'checked', false))).* "
            "from public.grocery_lines g"
        )
        return held

    monkeypatch.setattr(kitchen, "lock_for_sheet_add", then_another_lists_flour)
    answer = await _gro_answer(week, rid, [_pick(FLOUR, 300, "g", True)])
    assert answer["raised"] == []
    assert sorted(_gro_lines(week)) == [
        (50, "g", False),
        (200, "g", True),
        (300, "g", False),
    ]


async def test_an_add_beside_a_store_delete_does_not_deadlock(week: RealDb) -> None:
    week.execute("update public.household_members set agents_can_delete = true")
    rid = await _sheet_recipe("Loaf", (FLOUR, 300, "g"))
    await _sheet_log(rid)
    line = await _gro_flour_line(week)
    hold = await _gro_hold_line(week, line, 500)
    try:
        add = _gro_task(_gro_sheet_add(rid))
        await _gro_waiting(week, 1)
        delete = _gro_task(
            call_kitchen_tool(
                OWNER,
                "delete_store",
                {"id": SECOND_STORE, "lines": "move", "move_to": STORE},
            )
        )
        await _gro_waiting(week, 2)
        hold.commit()
    finally:
        hold.close()
    done = await asyncio.wait_for(asyncio.gather(add, delete), 30)
    assert done[1].get("isError") is not True, done[1]
    assert _gro_lines(week) == [(800, "g", False)]
    assert (
        week.scalar(
            "select count(*) from public.grocery_stores where id = %s", (SECOND_STORE,)
        )
        == 0
    )


async def test_an_add_beside_a_food_merge_does_not_deadlock_or_lose_the_amount(
    week: RealDb,
) -> None:
    week.execute("update public.household_members set agents_can_delete = true")
    rid = await _sheet_recipe("Loaf", (FLOUR, 300, "g"))
    await _sheet_log(rid)
    line = await _gro_flour_line(week)
    hold = await _gro_hold_line(week, line, 500)
    try:
        add = _gro_task(_gro_sheet_add(rid))
        await _gro_waiting(week, 1)
        merge = _gro_task(merge_foods_tool(MILK, FLOUR))
        await _gro_waiting(week, 2)
        hold.commit()
    finally:
        hold.close()
    done = await asyncio.wait_for(asyncio.gather(add, merge), 30)
    assert done[1].get("isError") is not True, done[1]
    assert week.rows(
        "select amount::float8, food_id::text from public.grocery_lines"
    ) == [(800, MILK)]


# ---- the agent's tools, unchanged


async def test_the_agent_tools_on_a_food_listed_at_four_cups_leave_it_at_four_or_eight(
    week: RealDb,
) -> None:
    week.execute("update public.household_members set agents_can_delete = true")
    rid = await _sheet_recipe("Pancakes", (FLOUR, 4, "cup"))
    await _sheet_log(rid)
    await _sheet_list_flour(4, "cup")
    window = {"from": plan_day(1), "to": plan_day(1)}
    for _ in range(2):
        added = await call_tool(OWNER, "add_missing_to_groceries", window)
        assert not failed(added), tool_text(added)
    assert _gro_lines(week) == [(4, "cup", False)]
    again = await call_kitchen_tool(
        OWNER, "add_grocery_line", {"kind": "food", "food_id": FLOUR, "store_id": STORE}
    )
    assert again.get("isError") is not True, again
    assert again["structuredContent"]["already_on_list"] is True
    assert _gro_lines(week) == [(4, "cup", False)]
    (line_id,) = [r[0] for r in week.rows("select id::text from public.grocery_lines")]
    for _ in range(2):
        edited = await call_kitchen_tool(
            OWNER, "update_grocery_line", {"id": line_id, "amount": 8}
        )
        assert edited.get("isError") is not True, edited
    assert _gro_lines(week) == [(8, "cup", False)]


async def test_an_agent_edit_with_the_persons_switch_off_is_refused_and_changes_nothing(
    week: RealDb,
) -> None:
    await _sheet_list_flour(4, "cup")
    (line_id,) = [r[0] for r in week.rows("select id::text from public.grocery_lines")]
    week.execute(
        "update public.household_members set agents_can_delete = false where user_id = %s",
        (ALICE,),
    )
    refused = await call_kitchen_tool(
        OWNER, "update_grocery_line", {"id": line_id, "amount": 8}
    )
    assert refused.get("isError") is True
    assert "Your agents can delete is Off" in str(refused)
    assert _gro_lines(week) == [(4, "cup", False)]
