"""The tools the api has ported, declared here and not read off the registry.

The parity replay (``tests/parity/test_parity.py``) runs the goldens of these tools
and skips the rest. Read off the registry, a tool that fell out of registration
would skip its goldens and leave the suite green; declared here, the replay fails
until the registry and this list agree. A phase that ports a tool adds it here, in
its domain's line.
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
    }
)
