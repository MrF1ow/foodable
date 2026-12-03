"""The inputs ``findMissingMentions`` gets in
``apps/server/src/domain/recipe-mentions.test.ts``, recorded by wrapping it in a copy
of that test. ``tests/domains/recipes/test_service.py`` asks the TypeScript function
for the answers at test time."""

# The recorded steps keep their en dashes: they are what TypeScript is given.
# ruff: noqa: RUF001

from typing import Any

CASES: list[dict[str, Any]] = [
    {
        "instructions": "Soak the wide rice noodles if using dried until pliable (al dente), "
        "drain, toss with a little oil to separate, and preheat a wok or "
        "large skillet over high heat until very hot.\n"
        "Heat vegetable oil until shimmering, add minced garlic and sauté "
        "about 30 seconds until fragrant and lightly golden.\n"
        "Add sliced chicken thigh, spread into a single layer and sear 1–2 "
        "minutes, then stir-fry another 1–2 minutes until the edges are "
        "browned and mostly cooked through.\n"
        "Toss in chopped Chinese broccoli and stir-fry 1–2 minutes until "
        "stems are crisp-tender and leaves wilt.\n"
        "Add the noodles, dark soy sauce, light soy sauce, oyster sauce, and "
        "sugar; toss vigorously 1–2 minutes over high heat so the sauce "
        "coats the noodles and begins to caramelize.\n"
        "Push the noodles to one side, pour in the lightly beaten egg and "
        "scramble 30–45 seconds until just set, then fold the egg into the "
        "noodles.\n"
        "Toss everything together another 30–60 seconds to develop a little "
        "char; finish with crushed chili flakes to taste and serve "
        "immediately.",
        "ingredients": [
            {"name": "wide rice noodles"},
            {"name": "dark soy sauce"},
            {"name": "light soy sauce"},
            {"name": "oyster sauce"},
            {"name": "sugar"},
            {"name": "vegetable oil"},
            {"name": "garlic"},
            {"name": "chicken thigh"},
            {"name": "Chinese broccoli"},
            {"name": "crushed chili flakes"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "Add the noodles.",
        "ingredients": [{"name": "egg noodles"}],
        "vocabulary": [],
    },
    {
        "instructions": "Scramble the egg.",
        "ingredients": [{"name": "egg noodles"}],
        "vocabulary": [],
    },
    {
        "instructions": "Season with salt.",
        "ingredients": [{"name": "salt"}],
        "vocabulary": [],
    },
    {
        "instructions": "Toss with a little oil.",
        "ingredients": [{"name": "vegetable oil", "foodName": "Vegetable oil"}],
        "vocabulary": [],
    },
    {
        "instructions": "Stir in the soy sauce.",
        "ingredients": [{"name": "dark soy sauce"}],
        "vocabulary": [],
    },
    {
        "instructions": "Beat the eggs.",
        "ingredients": [{"name": "large ones", "foodName": "Eggs"}],
        "vocabulary": [],
    },
    {
        "instructions": "Chop the tomatoes.",
        "ingredients": [{"name": "tomato"}],
        "vocabulary": [],
    },
    {
        "instructions": "Chop the tomato.",
        "ingredients": [{"name": "tomatoes"}],
        "vocabulary": [],
    },
    {
        "instructions": "Stir in the gochujang.",
        "ingredients": [{"name": "red paste", "foodId": "f-1"}],
        "vocabulary": [{"name": "Gochujang", "foodId": "f-1"}],
    },
    {"instructions": "Boil water.", "ingredients": [], "vocabulary": []},
    {"instructions": "Add cold water.", "ingredients": [], "vocabulary": []},
    {"instructions": "Pour in the boiling water.", "ingredients": [], "vocabulary": []},
    {"instructions": "Add ice.", "ingredients": [], "vocabulary": []},
    {"instructions": "Drop in a few ice cubes.", "ingredients": [], "vocabulary": []},
    {"instructions": "Top with ice water.", "ingredients": [], "vocabulary": []},
    {
        "instructions": "Boil water. Add ice.",
        "ingredients": [],
        "vocabulary": [
            {"name": "Water", "foodId": "w"},
            {"name": "Ice", "foodId": "i"},
        ],
    },
    {"instructions": "Pour over the sauce.", "ingredients": [], "vocabulary": []},
    {"instructions": "Heat the pan.", "ingredients": [], "vocabulary": []},
    {"instructions": "Stir the mixture.", "ingredients": [], "vocabulary": []},
    {
        "instructions": "Preheat a wok or large skillet.",
        "ingredients": [],
        "vocabulary": [],
    },
    {
        "instructions": "Whisk the batter into the dough.",
        "ingredients": [],
        "vocabulary": [],
    },
    {
        "instructions": "Toss with the dressing and the marinade.",
        "ingredients": [],
        "vocabulary": [],
    },
    {
        "instructions": "Heat the pan. Pour over the sauce.",
        "ingredients": [],
        "vocabulary": [
            {"name": "Pan", "foodId": "p"},
            {"name": "Sauce", "foodId": "s"},
        ],
    },
    {
        "instructions": "Add 2 eggs and stir.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {"instructions": "Add two eggs.", "ingredients": [], "vocabulary": []},
    {"instructions": "Add 1/2 onion.", "ingredients": [], "vocabulary": []},
    {
        "instructions": "Fry 2 finely chopped onions.",
        "ingredients": [],
        "vocabulary": [],
    },
    {
        "instructions": "Stir in a spoon of gochujang.",
        "ingredients": [{"name": "rice"}],
        "vocabulary": [{"name": "Gochujang", "foodId": "food-gochu"}],
    },
    {
        "instructions": "Beat the eggs.",
        "ingredients": [],
        "vocabulary": [{"name": "Eggs", "foodId": "food-egg"}],
    },
    {"instructions": "Add 2 eggs and 1 onion.", "ingredients": [], "vocabulary": []},
    {
        "instructions": "Add 2 eggs and 1 onion.",
        "ingredients": [],
        "vocabulary": [],
        "dismissed": ["egg"],
    },
    {
        "instructions": "Heat butter, then add the onion.\nAdd the egg.\nMore egg.",
        "ingredients": [],
        "vocabulary": [],
    },
    {"instructions": "Add the egg.\nAdd 3 eggs.", "ingredients": [], "vocabulary": []},
    {
        "instructions": "Splash in some dark soy sauce.",
        "ingredients": [],
        "vocabulary": [],
    },
    {"instructions": "Splash in some soy sauce.", "ingredients": [], "vocabulary": []},
    {
        "instructions": "Splash in some dark soy sauce.",
        "ingredients": [{"name": "soy sauce"}],
        "vocabulary": [],
    },
    {
        "instructions": "Splash in some dark soy sauce.",
        "ingredients": [{"name": "soy"}],
        "vocabulary": [],
    },
    {"instructions": "Use a pegged board.", "ingredients": [], "vocabulary": []},
    {"instructions": "The riceball rolled.", "ingredients": [], "vocabulary": []},
    {
        "instructions": "Garnish with cilantro.\nServe with lime (optional).",
        "ingredients": [],
        "vocabulary": [],
    },
    {
        "instructions": "Meanwhile, keep stirring the pot and watch it carefully as it "
        "thickens keep stirring the pot and watch it carefully as it "
        "thickens keep stirring the pot and watch it carefully as it "
        "thickens keep stirring the pot and watch it carefully as it "
        "thickens keep stirring the pot and watch it carefully as it "
        "thickens then add the egg and keep stirring until the whole thing "
        "comes together nicelyand keep stirring until the whole thing comes "
        "together nicelyand keep stirring until the whole thing comes "
        "together nicely.",
        "ingredients": [],
        "vocabulary": [],
    },
    {"instructions": None, "ingredients": [], "vocabulary": []},
    {"instructions": "", "ingredients": [], "vocabulary": []},
    {
        "instructions": "Add the chicken, stock and rice.",
        "ingredients": [
            {"name": "chicken breast"},
            {"name": "vegetable stock"},
            {"name": "rice"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "Place the chicken, breast side up, in the pan.",
        "ingredients": [{"name": "whole chicken"}],
        "vocabulary": [],
    },
    {
        "instructions": "Fry until brown. Rice goes in next.",
        "ingredients": [{"name": "rice"}],
        "vocabulary": [],
    },
    {
        "instructions": "Beat the egg, white sugar and vanilla.",
        "ingredients": [{"name": "egg"}, {"name": "sugar"}, {"name": "vanilla"}],
        "vocabulary": [],
    },
    {
        "instructions": "Heat the oven to 350. Eggs should be at room temperature.",
        "ingredients": [],
        "vocabulary": [],
    },
    {
        "instructions": "Drain the pasta and toss.",
        "ingredients": [{"name": "spaghetti"}],
        "vocabulary": [],
    },
    {
        "instructions": "Top with the cheese.",
        "ingredients": [{"name": "shredded cheddar"}],
        "vocabulary": [],
    },
    {
        "instructions": "Add the noodles.",
        "ingredients": [{"name": "udon"}],
        "vocabulary": [],
    },
    {
        "instructions": "Slice the peppers.",
        "ingredients": [{"name": "jalapenos"}],
        "vocabulary": [],
    },
    {
        "instructions": "Pour in the broth.",
        "ingredients": [{"name": "chicken stock"}],
        "vocabulary": [],
    },
    {
        "instructions": "Tear the lettuce.",
        "ingredients": [{"name": "romaine hearts"}],
        "vocabulary": [],
    },
    {
        "instructions": "Top with the cheese.",
        "ingredients": [{"name": "rice"}],
        "vocabulary": [],
    },
    {
        "instructions": "Top with green onions.",
        "ingredients": [{"name": "scallions"}],
        "vocabulary": [],
    },
    {
        "instructions": "Top with spring onions.",
        "ingredients": [{"name": "scallions"}],
        "vocabulary": [],
    },
    {
        "instructions": "Whisk in the corn starch.",
        "ingredients": [{"name": "cornstarch"}],
        "vocabulary": [],
    },
    {
        "instructions": "Garnish with coriander.",
        "ingredients": [{"name": "cilantro"}],
        "vocabulary": [],
    },
    {
        "instructions": "Slice the courgette.",
        "ingredients": [{"name": "zucchini"}],
        "vocabulary": [],
    },
    {
        "instructions": "Roast the aubergine.",
        "ingredients": [{"name": "eggplant"}],
        "vocabulary": [],
    },
    {
        "instructions": "Add the prawns.",
        "ingredients": [{"name": "shrimp"}],
        "vocabulary": [],
    },
    {
        "instructions": "Add the chilli.",
        "ingredients": [{"name": "chili"}],
        "vocabulary": [],
    },
    {
        "instructions": "Pour in the stock.",
        "ingredients": [{"name": "vegetable broth"}],
        "vocabulary": [],
    },
    {"instructions": "Top with spring onions.", "ingredients": [], "vocabulary": []},
    {"instructions": "Whisk in the corn starch.", "ingredients": [], "vocabulary": []},
    {"instructions": "Add the prawns.", "ingredients": [], "vocabulary": []},
    {
        "instructions": "Top with green onions.",
        "ingredients": [],
        "vocabulary": [],
        "dismissed": ["scallion"],
    },
    {
        "instructions": "Top with scallions.",
        "ingredients": [],
        "vocabulary": [],
        "dismissed": ["green onions"],
    },
    {
        "instructions": "Coat in bread crumbs.",
        "ingredients": [{"name": "breadcrumbs"}],
        "vocabulary": [],
    },
    {
        "instructions": "Toss in bread crumbs.",
        "ingredients": [{"name": "panko breadcrumbs"}],
        "vocabulary": [],
    },
    {
        "instructions": "Toss in breadcrumbs.",
        "ingredients": [{"name": "bread crumbs"}],
        "vocabulary": [],
    },
    {
        "instructions": "Fold in the yoghurt.",
        "ingredients": [{"name": "yogurt"}],
        "vocabulary": [],
    },
    {
        "instructions": "Stir in the yogurt.",
        "ingredients": [{"name": "yoghurt"}],
        "vocabulary": [],
    },
    {
        "instructions": "Add the chilli flakes.",
        "ingredients": [{"name": "chili flakes"}],
        "vocabulary": [],
    },
    {
        "instructions": "Add the chili flakes.",
        "ingredients": [{"name": "red pepper flakes"}],
        "vocabulary": [],
    },
    {
        "instructions": "Add the red pepper flakes.",
        "ingredients": [{"name": "chilli flakes"}],
        "vocabulary": [],
    },
    {
        "instructions": "Sprinkle over the onions.",
        "ingredients": [{"name": "green onions"}],
        "vocabulary": [],
    },
    {
        "instructions": "Season with pepper.",
        "ingredients": [{"name": "black peppercorns"}],
        "vocabulary": [],
    },
    {
        "instructions": "Season with pepper.",
        "ingredients": [{"name": "peppercorns"}],
        "vocabulary": [],
    },
    {
        "instructions": "Pour in the broth.",
        "ingredients": [{"name": "chicken bouillon cubes"}],
        "vocabulary": [],
    },
    {
        "instructions": "Splash in the hot sauce.",
        "ingredients": [{"name": "sriracha"}],
        "vocabulary": [],
    },
    {
        "instructions": "Cook until the oil separates.",
        "ingredients": [{"name": "ghee"}],
        "vocabulary": [],
    },
    {
        "instructions": "Garnish with coriander.",
        "ingredients": [{"name": "cilantro"}],
        "vocabulary": [],
    },
    {"instructions": "Add the red pepper flakes.", "ingredients": [], "vocabulary": []},
    {"instructions": "Add the chilli flakes.", "ingredients": [], "vocabulary": []},
    {"instructions": "Add the chili flakes.", "ingredients": [], "vocabulary": []},
    {"instructions": "Coat in bread crumbs.", "ingredients": [], "vocabulary": []},
    {"instructions": "Fold in the yoghurt.", "ingredients": [], "vocabulary": []},
    {
        "instructions": "Add the red pepper flakes.",
        "ingredients": [],
        "vocabulary": [],
        "dismissed": ["chilli flake"],
    },
    {
        "instructions": "Add 2 tsp ground coriander.",
        "ingredients": [{"name": "turmeric"}],
        "vocabulary": [],
    },
    {
        "instructions": "Toast the coriander seeds.",
        "ingredients": [{"name": "cumin seeds"}],
        "vocabulary": [],
    },
    {
        "instructions": "Add the coriander powder.",
        "ingredients": [{"name": "cumin"}],
        "vocabulary": [],
    },
    {
        "instructions": "Add the ground coriander.",
        "ingredients": [{"name": "cilantro"}],
        "vocabulary": [],
    },
    {
        "instructions": "Garnish with fresh coriander.",
        "ingredients": [{"name": "ground coriander"}],
        "vocabulary": [],
    },
    {
        "instructions": "Add the ground coriander.",
        "ingredients": [{"name": "ground coriander"}],
        "vocabulary": [],
    },
    {
        "instructions": "Toast the coriander seeds.",
        "ingredients": [{"name": "coriander seed"}],
        "vocabulary": [],
    },
    {
        "instructions": "Add the ground coriander.",
        "ingredients": [{"name": "coriander seeds"}],
        "vocabulary": [],
    },
    {
        "instructions": "Whisk the egg whites to stiff peaks.",
        "ingredients": [{"name": "4 large eggs"}],
        "vocabulary": [],
    },
    {
        "instructions": "Whisk the egg yolks with the sugar.",
        "ingredients": [{"name": "3 eggs"}, {"name": "sugar"}],
        "vocabulary": [],
    },
    {
        "instructions": "Add 2 tbsp lemon juice.",
        "ingredients": [{"name": "2 lemons"}],
        "vocabulary": [],
    },
    {
        "instructions": "Stir in the lime juice and onion.",
        "ingredients": [{"name": "1 lime"}, {"name": "1/2 red onion"}],
        "vocabulary": [],
    },
    {
        "instructions": "Grate the orange zest.",
        "ingredients": [{"name": "1 orange"}],
        "vocabulary": [],
    },
    {"instructions": "Add the lemon juice.", "ingredients": [], "vocabulary": []},
    {"instructions": "Whisk the egg whites.", "ingredients": [], "vocabulary": []},
    {
        "instructions": "Add the lemon juice.",
        "ingredients": [{"name": "lime"}],
        "vocabulary": [],
    },
    {
        "instructions": "Add the passion fruit juice.",
        "ingredients": [{"name": "passion fruit"}],
        "vocabulary": [{"name": "Passion fruit juice", "foodId": "p"}],
    },
    {
        "instructions": "Add the passion fruit juice.",
        "ingredients": [],
        "vocabulary": [{"name": "Passion fruit juice", "foodId": "p"}],
    },
    {
        "instructions": "Season with kosher salt.",
        "ingredients": [{"name": "salt"}],
        "vocabulary": [],
    },
    {
        "instructions": "Slice the red onion.",
        "ingredients": [{"name": "onion"}],
        "vocabulary": [],
    },
    {
        "instructions": "Splash in some dark soy sauce.",
        "ingredients": [{"name": "soy sauce"}],
        "vocabulary": [],
    },
    {
        "instructions": "Spread on the peanut butter.",
        "ingredients": [{"name": "butter"}],
        "vocabulary": [],
    },
    {
        "instructions": "Stir in the coconut milk.",
        "ingredients": [{"name": "milk"}],
        "vocabulary": [],
    },
    {
        "instructions": "Add the red pepper.",
        "ingredients": [{"name": "black pepper"}],
        "vocabulary": [],
    },
    {
        "instructions": "Season with kosher salt.",
        "ingredients": [{"name": "x", "foodId": "salt"}],
        "vocabulary": [{"name": "Salt", "foodId": "salt"}],
    },
    {
        "instructions": "Cream the butter and sugar until fluffy.",
        "ingredients": [{"name": "butter"}, {"name": "sugar"}],
        "vocabulary": [],
    },
    {
        "instructions": "Cream butter and sugar until fluffy.",
        "ingredients": [{"name": "butter"}, {"name": "sugar"}],
        "vocabulary": [],
    },
    {
        "instructions": "For the sake of time, use leftover rice.",
        "ingredients": [{"name": "rice"}],
        "vocabulary": [],
    },
    {
        "instructions": "Bread the chicken cutlets.",
        "ingredients": [{"name": "chicken cutlets"}, {"name": "panko breadcrumbs"}],
        "vocabulary": [],
    },
    {
        "instructions": "Roast until the edges turn orange.",
        "ingredients": [{"name": "carrots"}],
        "vocabulary": [],
    },
    {
        "instructions": "Lightly flour the surface.",
        "ingredients": [{"name": "dough"}],
        "vocabulary": [],
    },
    {
        "instructions": "Salt the water generously.",
        "ingredients": [{"name": "spaghetti"}],
        "vocabulary": [],
    },
    {
        "instructions": "Butter a baking dish.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Serve with ice cream.",
        "ingredients": [{"name": "apples"}],
        "vocabulary": [],
    },
    {"instructions": "Whip the cream.", "ingredients": [], "vocabulary": []},
    {"instructions": "Add the cream, then stir.", "ingredients": [], "vocabulary": []},
    {"instructions": "Salt and pepper to taste.", "ingredients": [], "vocabulary": []},
    {"instructions": "Add a splash of sake.", "ingredients": [], "vocabulary": []},
    {"instructions": "Peel the orange.", "ingredients": [], "vocabulary": []},
    {"instructions": "Squeeze in 2 oranges.", "ingredients": [], "vocabulary": []},
    {"instructions": "Heat oil in the pan.", "ingredients": [], "vocabulary": []},
    {
        "instructions": "Mince the garlic.",
        "ingredients": [{"name": "garlic"}],
        "vocabulary": [{"name": "Mince", "foodId": "x"}],
    },
    {
        "instructions": "Toast the sesame seeds.",
        "ingredients": [{"name": "sesame seeds"}],
        "vocabulary": [{"name": "Toast", "foodId": "x"}],
    },
    {
        "instructions": "Bake until the cake springs back.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [{"name": "Cake", "foodId": "x"}],
    },
    {
        "instructions": "Roast the carrots.",
        "ingredients": [{"name": "carrots"}],
        "vocabulary": [{"name": "Roast", "foodId": "x"}],
    },
    {
        "instructions": "Stir until it thickens, then steam.",
        "ingredients": [{"name": "milk"}],
        "vocabulary": [{"name": "Steam", "foodId": "x"}],
    },
    {
        "instructions": "Add the dates.",
        "ingredients": [{"name": "dates"}],
        "vocabulary": [{"name": "Date", "foodId": "x"}],
    },
    {
        "instructions": "Don't stir the egg until it starts to set.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "Do not overcook the shrimp or they turn rubbery.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "Don't crowd the mushrooms in the pan.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "Be careful not to burn the garlic.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "Do not let the butter brown.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "Don't rinse the chicken before cooking.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "Never wash mushrooms under running water.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "Avoid overmixing the eggs into the noodles.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "Toss gently without breaking the tofu.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "Do not peel the potatoes.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "Don't skip toasting the sesame seeds.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "Do not overcrowd the pan and scramble the eggs.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "Don't stir for a minute and then crack in the egg.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "Stir until no lumps remain and the butter has melted.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "Cook without moving the noodles and scramble the egg.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "No need to salt the water and add the eggs.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "Rinse the rice until not cloudy and add the coconut milk.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "You cannot skip the eggs here.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "Never omit the butter.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "Do not skip the cheese.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "Make sure not to burn the garlic.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "Do not stir the honey in.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "Do not add the cheese until the end.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "Cook the beef until no longer pink and add the broccoli.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "Without stirring the noodles crack the egg over.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "This no-bake cake needs cream cheese and sugar.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "For no-knead bread, stir the yeast into the flour.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "Make a two-egg omelette with cheese.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "Do not add any butter; skip the cheese.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "Without yogurt the sauce will split.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "If you don't have shallots, use onion instead; no cream needed.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "Do not substitute honey for sugar.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "Substitute almond milk for regular milk if vegan.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "Avoid using garlic powder here, it burns.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "Do not add any butter or cheese.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "Skip the cheese and butter.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "Do not stir in the butter.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "You don't need to add the cheese.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "Be careful not to add the egg.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "No cream, no butter.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "Without adding the cheese it is lighter.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "Do not add the butter and scramble the egg.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "Skip the cheese and fold in the egg.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "Use the eggs instead of flax.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "Use butter rather than oil.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "Use honey instead of sugar.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "Use honey in place of sugar.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "Use honey instead.",
        "ingredients": [
            {"name": "200 g flat rice noodles"},
            {"name": "2 tbsp oyster sauce"},
            {"name": "1 tbsp soy sauce"},
        ],
        "vocabulary": [],
    },
    {
        "instructions": "Stir in the ginger-garlic paste.",
        "ingredients": [{"name": "1 tbsp oil"}],
        "vocabulary": [],
    },
    {
        "instructions": "Glaze with a honey-soy mixture.",
        "ingredients": [{"name": "1 tbsp oil"}],
        "vocabulary": [],
    },
    {
        "instructions": "Brush the pastry with egg-wash.",
        "ingredients": [{"name": "1 tbsp oil"}],
        "vocabulary": [],
    },
    {
        "instructions": "Brush the pastry with egg wash.",
        "ingredients": [{"name": "1 tbsp oil"}],
        "vocabulary": [],
    },
    {
        "instructions": "Use sugar-free syrup.",
        "ingredients": [{"name": "1 tbsp oil"}],
        "vocabulary": [],
    },
    {
        "instructions": "This is egg-free and dairy-free.",
        "ingredients": [{"name": "1 tbsp oil"}],
        "vocabulary": [],
    },
    {
        "instructions": "Cook in a tomato-based sauce.",
        "ingredients": [{"name": "1 tbsp oil"}],
        "vocabulary": [],
    },
    {
        "instructions": "Brush with honey-glazed sauce.",
        "ingredients": [{"name": "1 tbsp oil"}],
        "vocabulary": [],
    },
    {
        "instructions": "Use a non-dairy topping.",
        "ingredients": [{"name": "1 tbsp oil"}],
        "vocabulary": [],
    },
    {
        "instructions": "Season with lemon-pepper.",
        "ingredients": [{"name": "1 tbsp oil"}],
        "vocabulary": [],
    },
    {
        "instructions": "Season with salt-and-pepper.",
        "ingredients": [{"name": "1 tbsp oil"}],
        "vocabulary": [],
    },
    {
        "instructions": "Whisk in the half-and-half.",
        "ingredients": [{"name": "1 tbsp oil"}],
        "vocabulary": [],
    },
    {
        "instructions": "Mix in the gluten-free flour.",
        "ingredients": [{"name": "1 tbsp oil"}],
        "vocabulary": [],
    },
    {
        "instructions": "Pour in the low-fat milk.",
        "ingredients": [{"name": "1 tbsp oil"}],
        "vocabulary": [],
    },
    {
        "instructions": "Season the lamb rack generously.",
        "ingredients": [{"name": "1 tbsp oil"}],
        "vocabulary": [],
    },
    {
        "instructions": "Roast the rack of lamb.",
        "ingredients": [{"name": "1 tbsp oil"}],
        "vocabulary": [],
    },
    {
        "instructions": "Set the lamb on the wire rack.",
        "ingredients": [{"name": "1 tbsp oil"}],
        "vocabulary": [],
    },
    {
        "instructions": "Use a cooling rack.",
        "ingredients": [{"name": "1 tbsp oil"}],
        "vocabulary": [],
    },
    {
        "instructions": "Whisk in 2% milk until smooth.",
        "ingredients": [],
        "vocabulary": [],
    },
    {"instructions": "Pour in 1% milk.", "ingredients": [], "vocabulary": []},
    {"instructions": "Pour in 2 percent milk.", "ingredients": [], "vocabulary": []},
    {
        "instructions": "Brown the 80/20 ground beef.",
        "ingredients": [],
        "vocabulary": [],
    },
    {
        "instructions": "Brown the 90/10 ground beef.",
        "ingredients": [],
        "vocabulary": [],
    },
    {"instructions": "Add 1/2 onion.", "ingredients": [], "vocabulary": []},
    {"instructions": "Add 3/4 onion.", "ingredients": [], "vocabulary": []},
    {"instructions": "Add 2 eggs.", "ingredients": [], "vocabulary": []},
    {"instructions": "Add 1 1/2 onions.", "ingredients": [], "vocabulary": []},
    {"instructions": "Add 1 1/2 onions.", "ingredients": [], "vocabulary": []},
    {"instructions": "Add 1½ onions.", "ingredients": [], "vocabulary": []},
    {"instructions": "Add 2 ½ onions.", "ingredients": [], "vocabulary": []},
    {"instructions": "Add 2-3 eggs.", "ingredients": [], "vocabulary": []},
    {"instructions": "Add 2 to 3 eggs.", "ingredients": [], "vocabulary": []},
    {"instructions": "Add two to three eggs.", "ingredients": [], "vocabulary": []},
    {"instructions": "Add 3 garlic cloves.", "ingredients": [], "vocabulary": []},
    {"instructions": "Add 2 onion slices.", "ingredients": [], "vocabulary": []},
    {"instructions": "Add 1 onion tin.", "ingredients": [], "vocabulary": []},
    {"instructions": "Add 2 egg pieces.", "ingredients": [], "vocabulary": []},
    {"instructions": "Add 2 eggs.", "ingredients": [], "vocabulary": []},
    {"instructions": "Add 2 eggs and stir.", "ingredients": [], "vocabulary": []},
    {"instructions": "Add 400 g chicken.", "ingredients": [], "vocabulary": []},
    {"instructions": "Add 3 cloves garlic.", "ingredients": [], "vocabulary": []},
    {
        "instructions": "Boil the pot.\n"
        "Push them aside, pour in the lightly beaten egg and scramble.",
        "ingredients": [],
        "vocabulary": [],
    },
    {
        "instructions": "Fold in the Jalapeño, then add 2 EGGS.",
        "ingredients": [{"name": "x"}],
        "vocabulary": [{"name": "jalapeño"}],
    },
    {
        "instructions": "Simmer the sauce gently while you stir and taste it Simmer the "
        "sauce gently while you stir and taste it Simmer the sauce gently "
        "while you stir and taste it Simmer the sauce gently while you stir "
        "and taste it pour in the egg and keep stirring until everything is "
        "glossy and thick  and keep stirring until everything is glossy and "
        "thick  and keep stirring until everything is glossy and thick  and "
        "keep stirring until everything is glossy and thick .",
        "ingredients": [],
        "vocabulary": [],
    },
    {"instructions": "Boil.\nDrain.\nAdd garlic.", "ingredients": [], "vocabulary": []},
    {
        "instructions": "Add 2 eggs.",
        "ingredients": [],
        "vocabulary": [],
        "dismissed": ["Eggs"],
    },
    {
        "instructions": "Add the all-purpose flour.",
        "ingredients": [],
        "vocabulary": [],
        "dismissed": ["all purpose flour"],
    },
    {
        "instructions": "Add the all purpose flour.",
        "ingredients": [],
        "vocabulary": [],
        "dismissed": ["all-purpose flour"],
    },
    {
        "instructions": "Add the pickled beets.",
        "ingredients": [],
        "vocabulary": [{"name": "Pickled Beets", "foodId": "b"}],
    },
    {
        "instructions": "Add the pickled beets.",
        "ingredients": [],
        "vocabulary": [{"name": "Pickled Beets", "foodId": "b"}],
        "dismissed": ["Pickled beet"],
    },
    {
        "instructions": "Add the jalapeño.",
        "ingredients": [],
        "vocabulary": [{"name": "Jalapeño", "foodId": "j"}],
    },
    {"instructions": "Add the jalapeño.", "ingredients": [], "vocabulary": []},
    {
        "instructions": "Top with Gruyère.",
        "ingredients": [],
        "vocabulary": [{"name": "Gruyère", "foodId": "g"}],
    },
    {
        "instructions": "Add the jalapeño.",
        "ingredients": [{"name": "jalapeno"}],
        "vocabulary": [],
    },
    {
        "instructions": "Beat the cream cheese until smooth.",
        "ingredients": [
            {"name": "Philadelphia Original", "foodName": "Philadelphia Original"}
        ],
        "vocabulary": [],
    },
    {
        "instructions": "Beat the cream cheese until smooth.",
        "ingredients": [
            {
                "name": "Philadelphia Original",
                "foodName": "Philadelphia Original",
                "genericFoodName": "Cream cheese",
            }
        ],
        "vocabulary": [],
    },
    {
        "instructions": "Whisk 2 eggs.",
        "ingredients": [{"name": "Happy Hens", "foodId": "product-1"}],
        "vocabulary": [{"name": "Eggs", "foodId": "plain-eggs"}],
    },
    {
        "instructions": "Whisk 2 eggs.",
        "ingredients": [
            {"name": "Happy Hens", "foodId": "product-1", "genericFoodId": "plain-eggs"}
        ],
        "vocabulary": [{"name": "Eggs", "foodId": "plain-eggs"}],
    },
    {
        "instructions": "Top with parmesan.",
        "ingredients": [{"name": "parmigiano-reggiano"}],
        "vocabulary": [],
    },
    {
        "instructions": "Top with parmigiano reggiano.",
        "ingredients": [{"name": "parmesan"}],
        "vocabulary": [],
    },
    {
        "instructions": "Top with parmigiano-reggiano.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Top with breadcrumbs and bake.",
        "ingredients": [{"name": "panko"}],
        "vocabulary": [],
    },
    {
        "instructions": "Top with bread crumbs and bake.",
        "ingredients": [{"name": "panko"}],
        "vocabulary": [],
    },
    {
        "instructions": "Top with breadcrumbs and bake.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Add cream of tartar.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Add cream of tartar.",
        "ingredients": [{"name": "cream of tartar"}],
        "vocabulary": [],
    },
    {
        "instructions": "Add cream of tartar.",
        "ingredients": [{"name": "heavy cream"}],
        "vocabulary": [],
    },
    {
        "instructions": "Use sugar-free syrup.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "This is egg-free and dairy-free.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Season with lemon-pepper.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "A gluten-free, butter-flavored cake.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Add the all-purpose flour.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Add olive-oil.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Stir in the cashew-milk.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Use a butter knife.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Set an egg timer.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Crush it in a garlic press.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Pass it through a salt shaker.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Cook in the rice cooker.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Use a pepper grinder.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Pour into the cheese board.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Brush with egg wash.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Use a butter knife to spread butter.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Stir in the almond milk.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Add oat milk.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Add soy milk.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Add rice milk.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Spread almond butter on top.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Spread cashew butter on top.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Blend in the cashew cream.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Top with coconut cream.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Stir in the almond milk.",
        "ingredients": [{"name": "milk"}],
        "vocabulary": [],
    },
    {
        "instructions": "Spread almond butter.",
        "ingredients": [{"name": "butter"}],
        "vocabulary": [],
    },
    {
        "instructions": "Blend in coconut cream.",
        "ingredients": [{"name": "cream"}],
        "vocabulary": [],
    },
    {
        "instructions": "Stir in the almond milk.",
        "ingredients": [{"name": "unsweetened almond milk"}],
        "vocabulary": [],
    },
    {
        "instructions": "Do not add any butter; skip the cheese.",
        "ingredients": [{"name": "chicken"}, {"name": "onion"}],
        "vocabulary": [],
    },
    {
        "instructions": "Without yogurt the sauce will split.",
        "ingredients": [{"name": "chicken"}, {"name": "onion"}],
        "vocabulary": [],
    },
    {
        "instructions": "If you don't have shallots, use onion instead; no cream needed.",
        "ingredients": [{"name": "chicken"}, {"name": "onion"}],
        "vocabulary": [],
    },
    {
        "instructions": "Do not substitute honey for sugar.",
        "ingredients": [{"name": "chicken"}, {"name": "onion"}],
        "vocabulary": [],
    },
    {
        "instructions": "Substitute almond milk for regular milk if vegan.",
        "ingredients": [{"name": "chicken"}, {"name": "onion"}],
        "vocabulary": [],
    },
    {
        "instructions": "Avoid using garlic powder here.",
        "ingredients": [{"name": "chicken"}, {"name": "onion"}],
        "vocabulary": [],
    },
    {
        "instructions": "Omit the salt.",
        "ingredients": [{"name": "chicken"}, {"name": "onion"}],
        "vocabulary": [],
    },
    {
        "instructions": "Leave out the mustard, or use it rather than ketchup.",
        "ingredients": [{"name": "chicken"}, {"name": "onion"}],
        "vocabulary": [],
    },
    {
        "instructions": "Use chicken instead of butter.",
        "ingredients": [{"name": "chicken"}, {"name": "onion"}],
        "vocabulary": [],
    },
    {
        "instructions": "Use chicken in place of lemon juice.",
        "ingredients": [{"name": "chicken"}, {"name": "onion"}],
        "vocabulary": [],
    },
    {
        "instructions": "Never add the honey, and don't add the butter either.",
        "ingredients": [{"name": "chicken"}, {"name": "onion"}],
        "vocabulary": [],
    },
    {
        "instructions": "Use honey instead.",
        "ingredients": [{"name": "chicken"}, {"name": "onion"}],
        "vocabulary": [],
    },
    {
        "instructions": "Do not stir; add 2 eggs.",
        "ingredients": [{"name": "chicken"}, {"name": "onion"}],
        "vocabulary": [],
    },
    {
        "instructions": "Skip the cheese, then add 2 eggs.",
        "ingredients": [{"name": "chicken"}, {"name": "onion"}],
        "vocabulary": [],
    },
    {
        "instructions": "Add 2 eggs.",
        "ingredients": [{"name": "chicken"}, {"name": "onion"}],
        "vocabulary": [],
    },
    {
        "instructions": "Skip the butter. Later, stir in the butter.",
        "ingredients": [{"name": "chicken"}, {"name": "onion"}],
        "vocabulary": [],
    },
    {
        "instructions": "Do not add the egg until the noodles are charred, then scramble it.",
        "ingredients": [{"name": "200 g flat rice noodles"}],
        "vocabulary": [],
    },
    {
        "instructions": "Do not add the egg until the pan is hot.",
        "ingredients": [{"name": "200 g flat rice noodles"}],
        "vocabulary": [],
    },
    {
        "instructions": "Do not stir in the eggs until the mixture has cooled.",
        "ingredients": [{"name": "200 g flat rice noodles"}],
        "vocabulary": [],
    },
    {
        "instructions": "Don't add the cheese too early or it will burn.",
        "ingredients": [{"name": "200 g flat rice noodles"}],
        "vocabulary": [],
    },
    {
        "instructions": "Make sure not to add the eggs all at once.",
        "ingredients": [{"name": "200 g flat rice noodles"}],
        "vocabulary": [],
    },
    {
        "instructions": "Never add the garlic before the onions are translucent.",
        "ingredients": [{"name": "200 g flat rice noodles"}],
        "vocabulary": [],
    },
    {
        "instructions": "Don't add the garlic until the oil shimmers.",
        "ingredients": [{"name": "200 g flat rice noodles"}],
        "vocabulary": [],
    },
    {
        "instructions": "Do not add the egg after the sauce thickens.",
        "ingredients": [{"name": "200 g flat rice noodles"}],
        "vocabulary": [],
    },
    {
        "instructions": "Don't add the butter too soon.",
        "ingredients": [{"name": "200 g flat rice noodles"}],
        "vocabulary": [],
    },
    {
        "instructions": "Do not add the egg right away.",
        "ingredients": [{"name": "200 g flat rice noodles"}],
        "vocabulary": [],
    },
    {
        "instructions": "Do not add the egg first.",
        "ingredients": [{"name": "200 g flat rice noodles"}],
        "vocabulary": [],
    },
    {
        "instructions": "Do not add the egg yet.",
        "ingredients": [{"name": "200 g flat rice noodles"}],
        "vocabulary": [],
    },
    {
        "instructions": "Do not add the egg at once.",
        "ingredients": [{"name": "200 g flat rice noodles"}],
        "vocabulary": [],
    },
    {
        "instructions": "Do not add any butter.",
        "ingredients": [{"name": "200 g flat rice noodles"}],
        "vocabulary": [],
    },
    {
        "instructions": "Do not add the egg.",
        "ingredients": [{"name": "200 g flat rice noodles"}],
        "vocabulary": [],
    },
    {
        "instructions": "Skip the cheese until later.",
        "ingredients": [{"name": "200 g flat rice noodles"}],
        "vocabulary": [],
    },
    {
        "instructions": "You can substitute the butter with oil and add the eggs.",
        "ingredients": [{"name": "chicken"}],
        "vocabulary": [],
    },
    {
        "instructions": "Substitute tofu for chicken and add the shrimp.",
        "ingredients": [{"name": "chicken"}],
        "vocabulary": [],
    },
    {
        "instructions": "Add the eggs and substitute butter for oil.",
        "ingredients": [{"name": "chicken"}],
        "vocabulary": [],
    },
    {
        "instructions": "Substitute oil for butter, then add the eggs.",
        "ingredients": [{"name": "chicken"}],
        "vocabulary": [],
    },
    {
        "instructions": "Substitute almond milk for regular milk if vegan.",
        "ingredients": [{"name": "chicken"}],
        "vocabulary": [],
    },
    {
        "instructions": "Do not substitute honey for sugar.",
        "ingredients": [{"name": "chicken"}],
        "vocabulary": [],
    },
    {
        "instructions": "Substitute honey for the sugar and the brown sugar.",
        "ingredients": [{"name": "chicken"}],
        "vocabulary": [],
    },
    {
        "instructions": "Honey can be substituted for sugar.",
        "ingredients": [{"name": "chicken"}],
        "vocabulary": [],
    },
    {
        "instructions": "Simmer until the sauce has the consistency of honey.",
        "ingredients": [{"name": "chicken"}],
        "vocabulary": [],
    },
    {
        "instructions": "Shape into a ball the size of a lemon.",
        "ingredients": [{"name": "chicken"}],
        "vocabulary": [],
    },
    {
        "instructions": "Beat until thick, like whipped cream.",
        "ingredients": [{"name": "chicken"}],
        "vocabulary": [],
    },
    {
        "instructions": "Cook until it has the texture of oatmeal and the thickness of "
        "honey.",
        "ingredients": [{"name": "chicken"}],
        "vocabulary": [],
    },
    {
        "instructions": "Cook until golden, the colour of honey.",
        "ingredients": [{"name": "chicken"}],
        "vocabulary": [],
    },
    {
        "instructions": "Whisk until smooth like mayonnaise.",
        "ingredients": [{"name": "chicken"}],
        "vocabulary": [],
    },
    {
        "instructions": "Whisk until creamy like yogurt.",
        "ingredients": [{"name": "chicken"}],
        "vocabulary": [],
    },
    {
        "instructions": "If you like, stir in the honey.",
        "ingredients": [{"name": "chicken"}],
        "vocabulary": [],
    },
    {
        "instructions": "You would like the honey here.",
        "ingredients": [{"name": "chicken"}],
        "vocabulary": [],
    },
    {
        "instructions": "Add the honey, then the consistency is fine.",
        "ingredients": [{"name": "chicken"}],
        "vocabulary": [],
    },
    {
        "instructions": "Roll into 12 egg-sized balls.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Divide the dough into lemon-sized pieces.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Shape into pea-sized crumbs.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Roll the dough into walnut-sized pieces.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Pinch off a walnut-size piece.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Roll into egg-size balls.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Pinch off walnut size pieces of dough.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Pinch off walnut sized pieces of dough.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Cook until honey-colored.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Cook until caramel-colored.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Cook until cream-coloured.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Cook until lemon-yellow.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Pour into an egg-shaped mold.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Add the walnuts, then roll into balls.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Cook until golden and add the honey.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Strain the curds through a coffee filter.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Line the tray with butter paper.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Strain through a cheese cloth.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Cut rounds with a wine glass.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Cook the batter in an egg ring.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Press the dough with a lemon squeezer.",
        "ingredients": [{"name": "flour"}],
        "vocabulary": [],
    },
    {
        "instructions": "Add 3 cloves garlic, minced.",
        "ingredients": [{"name": "garlic"}, {"name": "rice"}],
        "vocabulary": [{"name": "Cloves", "foodId": "f0"}],
    },
    {
        "instructions": "Mince 4 cloves of garlic.",
        "ingredients": [{"name": "garlic"}, {"name": "rice"}],
        "vocabulary": [{"name": "Cloves", "foodId": "f0"}],
    },
    {
        "instructions": "Mince 4 cloves of garlic.",
        "ingredients": [{"name": "rice"}],
        "vocabulary": [{"name": "Cloves", "foodId": "f0"}],
    },
    {
        "instructions": "Add 3 whole cloves to the rice.",
        "ingredients": [{"name": "garlic"}, {"name": "rice"}],
        "vocabulary": [{"name": "Cloves", "foodId": "f0"}],
    },
    {
        "instructions": "Roll the dough into a log and slice into rounds.",
        "ingredients": [],
        "vocabulary": [{"name": "Rolls", "foodId": "f0"}],
    },
    {
        "instructions": "Season the chicken, wrap in foil and bake.",
        "ingredients": [],
        "vocabulary": [{"name": "Wraps", "foodId": "f0"}],
    },
    {
        "instructions": "Dip the chicken in the egg, then the flour.",
        "ingredients": [],
        "vocabulary": [{"name": "Dip", "foodId": "f0"}],
    },
    {
        "instructions": "Spread the butter over the bread.",
        "ingredients": [],
        "vocabulary": [{"name": "Spread", "foodId": "f0"}],
    },
    {
        "instructions": "Glaze the ham with honey.",
        "ingredients": [],
        "vocabulary": [{"name": "Glaze", "foodId": "f0"}],
    },
    {
        "instructions": "Pickle the onion in vinegar.",
        "ingredients": [],
        "vocabulary": [{"name": "Pickles", "foodId": "f0"}],
    },
    {
        "instructions": "Fill the peppers, stuffing them tightly.",
        "ingredients": [],
        "vocabulary": [{"name": "Stuffing", "foodId": "f0"}],
    },
    {
        "instructions": "Serve with Stuffing on the side.",
        "ingredients": [],
        "vocabulary": [{"name": "Stuffing", "foodId": "f0"}],
    },
    {
        "instructions": "Add paneer in the pan.",
        "ingredients": [],
        "vocabulary": [{"name": "Paneer", "foodId": "f0"}],
    },
    {
        "instructions": "Scramble the eggs in the pan.",
        "ingredients": [],
        "vocabulary": [{"name": "Eggs", "foodId": "f0"}],
    },
]
