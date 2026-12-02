"""The tools the api has ported, declared here and not read off the registry.

The parity replay (``tests/parity/test_parity.py``) runs the goldens of these tools
and skips the rest. Read off the registry, a tool that fell out of registration
would skip its goldens and leave the suite green; declared here, the replay fails
until the registry and this list agree. A phase that ports a tool adds it here, in
its domain's line.

``EXPECTED_FAIL`` names recorded calls of a ported tool that cannot answer as
recorded yet, each with why. They are strict expected failures: the replay runs
them in order, the test is an expected failure while the call differs from its
golden, and fails once it matches, so the entry is removed then (P13 clears
``delete_account#2``). Declared one by one, so any other drift in that tool's goldens
still fails.
"""

PORTED: frozenset[str] = frozenset(
    {
        # P7: profile
        "get_profile",
        "get_current_time",
        "set_timezone",
        "set_weight_unit",
        "set_widget_display",
        "set_alcohol_tracking",
        # P7: settings (the goldens file them under notices)
        "get_notification_settings",
        "set_notification_settings",
        # P7: water
        "log_water",
        "get_water",
        "delete_water",
        # P7: weight (get_weight_trends lands with insights, P10)
        "log_weight",
        "get_weight",
        "update_weight",
        "delete_weight",
        # P7: rules
        "get_household_rules",
        "set_household_rules",
        # P8: household (adding people, roles, ownership, removal and the bot
        # token have no tool: they are app routes)
        "list_members",
        "get_household_config",
        "update_household_config",
        "delete_account",
        # P9: foods
        "search_food",
        "get_food",
        "convert_quantity",
        "upsert_food",
        "merge_foods",
        "link_product",
        "set_usual_product",
        "lookup_barcode",
        "remove_usual",
        "list_usuals",
        "rate_product",
    }
)

EXPECTED_FAIL: dict[str, str] = {
    # The recording removed the member's rows in every domain; until each domain
    # that holds them has its removal hook, the replay would answer differently.
    "delete_account#2": "checked from P13 when every hook exists (Q74)",
}
