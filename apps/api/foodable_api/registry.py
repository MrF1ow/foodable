"""The one list that wires domains into the api (I2).

A domain is one package under ``domains/`` with the same modules (``schemas``,
``service``, ``repository``, ``routes``, ``tools``, optional ``jobs``). Adding or
removing one is that package plus one line in ``DOMAINS``: ``create_app`` includes each
domain's router and asks it to register its MCP tools.

``flags`` (P5) is the first; the others arrive from P7 on. ``jobs`` (P6) and
``person_removal`` (P8) join ``Domain`` then, with defaults, so a domain written before
them keeps working.
"""

from collections.abc import Callable
from dataclasses import dataclass

from fastapi import APIRouter
from fastmcp import FastMCP

from foodable_api.domains.flags.routes import router as flags_router


@dataclass(frozen=True, slots=True)
class Domain:
    name: str
    router: APIRouter | None = None
    register_tools: Callable[[FastMCP], None] | None = None


DOMAINS: list[Domain] = [
    Domain(name="flags", router=flags_router),
]
