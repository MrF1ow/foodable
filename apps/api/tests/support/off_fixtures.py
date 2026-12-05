"""Open Food Facts from canned JSON: no test reaches the network.

The same files the TypeScript recording served (``apps/server/tests/parity/network.ts``),
through the transport a parity run's api uses (``food_source.canned_transport``).
"""

from pathlib import Path

import httpx

from foodable_api.core.food_source import (
    OFF_HOST,
    NetworkOffError,
    OffFoodSource,
    canned_transport,
)

OFF_DIR = Path(__file__).resolve().parent.parent / "fixtures" / "off"

__all__ = ["OFF_DIR", "OFF_HOST", "NetworkOffError", "fixture_source", "requests"]

# Every request the fixture source answered, for the test that shows no call left.
requests: list[httpx.Request] = []


def fixture_source(user_agent: str | None = "Foodable tests") -> OffFoodSource:
    """The real client over a transport that serves the fixtures."""
    return OffFoodSource(
        user_agent, transport=canned_transport(OFF_DIR, requests.append)
    )
