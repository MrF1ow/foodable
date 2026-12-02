"""The one list that wires domains into the api (I2).

A domain is one package under ``domains/`` with the same modules (``schemas``,
``service``, ``repository``, ``routes``, ``tools``, optional ``jobs``). Adding or
removing one is that package plus one line in ``DOMAINS``: ``create_app`` includes each
domain's router and asks it to register its MCP tools.

``flags`` (P5) is the first; the others arrive from P7 on. ``jobs`` are the domain's
background jobs, which the api's scheduler runs after the core ones (``core/jobs.py``,
I11); ``person_removal`` (P8) joins ``Domain`` then, with a default, so a domain
written before it keeps working.
"""

from collections.abc import Callable
from dataclasses import dataclass

from fastapi import APIRouter
from fastmcp import FastMCP

from foodable_api.core.jobs import Job
from foodable_api.domains.flags.routes import router as flags_router


@dataclass(frozen=True, slots=True)
class Domain:
    name: str
    router: APIRouter | None = None
    register_tools: Callable[[FastMCP], None] | None = None
    jobs: tuple[Job, ...] = ()


DOMAINS: list[Domain] = [
    Domain(name="flags", router=flags_router),
]
