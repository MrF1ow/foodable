"""The ``nutrition`` domain: a person's meals and their items (``meals``,
``meal_items``), meal import, and the reads over them (summary, trends, patterns,
goal progress, weight trends).

``service`` holds the one meal write path (``insert_meal``) that ``log_meal``, both
imports and the kitchen and recipe domains use. ``registry.DOMAINS`` lists it with
its router, tools and person-removal hook.
"""
