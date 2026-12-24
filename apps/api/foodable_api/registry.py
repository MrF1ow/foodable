"""The one list that wires domains into the api.

A domain is one package under ``domains/`` with the same modules (``schemas``,
``service``, ``repository``, ``routes``, ``tools``, optional ``jobs``). Adding or
removing one is that package plus one line in ``DOMAINS``: ``create_app`` includes each
domain's router and asks it to register its MCP tools.

``flags`` is the first. ``jobs`` are the domain's
background jobs, which the api's scheduler runs after the core ones (``core/jobs.py``). ``person_removal`` is the domain's part in removing a person
(``core/person_removal.py``): its ``before_lock`` and ``before_user`` stages run
in this list's order and its deletes in ``REMOVAL_ORDER`` (TS's), in one transaction. A table TS's
``deleteAllUserData`` deletes by name gets a step, even when it would cascade (water,
weight, the profile, the meals, and the goals, in the household's hook in TS's
slot), so both servers lock the person's rows in one order; the
rest (rules, settings) go with the ``users`` row by their ``on delete cascade`` key.
"""

from collections.abc import Callable
from dataclasses import dataclass

from fastapi import APIRouter
from fastmcp import FastMCP

from foodable_api.core.jobs import Job
from foodable_api.core.person_removal import PersonRemoval, person_rows
from foodable_api.domains.agent.routes import router as agent_router
from foodable_api.domains.flags.routes import router as flags_router
from foodable_api.domains.foods import tools as foods_tools
from foodable_api.domains.foods.routes import router as foods_router
from foodable_api.domains.goals import tools as goals_tools
from foodable_api.domains.goals.routes import router as goals_router
from foodable_api.domains.household import service as household_service
from foodable_api.domains.household import tools as household_tools
from foodable_api.domains.household.routes import router as household_router
from foodable_api.domains.kitchen import tools as kitchen_tools
from foodable_api.domains.kitchen.jobs import RESTOCK_JOB
from foodable_api.domains.kitchen.routes import router as kitchen_router
from foodable_api.domains.notices import tools as notices_tools
from foodable_api.domains.notices.jobs import NOTIFICATION_SWEEP_JOB
from foodable_api.domains.notices.routes import router as notices_router
from foodable_api.domains.nutrition import tools as nutrition_tools
from foodable_api.domains.nutrition.jobs import EXPORT_SWEEP_JOB
from foodable_api.domains.nutrition.routes import routes as nutrition_router
from foodable_api.domains.profile import tools as profile_tools
from foodable_api.domains.profile.routes import router as profile_router
from foodable_api.domains.recipes import repository as recipes_repository
from foodable_api.domains.recipes import tools as recipes_tools
from foodable_api.domains.recipes.jobs import (
    DRAFT_SWEEP_JOB,
    FALLBACK_RESNAPSHOT_JOB,
    FETCH_MEMORY_SWEEP_JOB,
)
from foodable_api.domains.recipes.routes import router as recipes_router
from foodable_api.domains.rules import tools as rules_tools
from foodable_api.domains.rules.routes import router as rules_router
from foodable_api.domains.settings import tools as settings_tools
from foodable_api.domains.settings.routes import router as settings_router
from foodable_api.domains.water import tools as water_tools
from foodable_api.domains.water.routes import router as water_router
from foodable_api.domains.weight import tools as weight_tools
from foodable_api.domains.weight.routes import router as weight_router


@dataclass(frozen=True, slots=True)
class Domain:
    name: str
    router: APIRouter | None = None
    register_tools: Callable[[FastMCP], None] | None = None
    jobs: tuple[Job, ...] = ()
    person_removal: PersonRemoval | None = None


DOMAINS: list[Domain] = [
    Domain(name="flags", router=flags_router),
    Domain(
        name="profile",
        router=profile_router,
        register_tools=profile_tools.register,
        person_removal=PersonRemoval(
            deletes=(person_rows("profiles", "delete profile"),)
        ),
    ),
    Domain(name="rules", router=rules_router, register_tools=rules_tools.register),
    Domain(
        name="settings",
        router=settings_router,
        register_tools=settings_tools.register,
    ),
    Domain(
        name="water",
        router=water_router,
        register_tools=water_tools.register,
        person_removal=PersonRemoval(
            deletes=(person_rows("water_log", "delete water log"),)
        ),
    ),
    Domain(
        name="weight",
        router=weight_router,
        register_tools=weight_tools.register,
        person_removal=PersonRemoval(
            deletes=(person_rows("weight_log", "delete weight log"),)
        ),
    ),
    Domain(name="foods", router=foods_router, register_tools=foods_tools.register),
    Domain(
        name="nutrition",
        router=nutrition_router,
        register_tools=nutrition_tools.register,
        jobs=(EXPORT_SWEEP_JOB,),
        person_removal=PersonRemoval(deletes=(person_rows("meals", "delete meals"),)),
    ),
    Domain(name="goals", router=goals_router, register_tools=goals_tools.register),
    Domain(
        name="kitchen",
        router=kitchen_router,
        register_tools=kitchen_tools.register,
        jobs=(RESTOCK_JOB,),
    ),
    Domain(
        name="recipes",
        router=recipes_router,
        register_tools=recipes_tools.register,
        jobs=(DRAFT_SWEEP_JOB, FETCH_MEMORY_SWEEP_JOB, FALLBACK_RESNAPSHOT_JOB),
        person_removal=PersonRemoval(
            deletes=(person_rows("recipe_portions", "delete recipe portions"),),
            # Just before the users row goes (TS's deleteAuthUser): an align of a
            # recipe the person has a version of and the removal would otherwise
            # wait on each other.
            before_user=recipes_repository.lock_aligns_for_person,
        ),
    ),
    Domain(
        name="notices",
        router=notices_router,
        register_tools=notices_tools.register,
        jobs=(NOTIFICATION_SWEEP_JOB,),
    ),
    Domain(name="agent", router=agent_router),
    Domain(
        name="household",
        router=household_router,
        register_tools=household_tools.register,
        person_removal=household_service.PERSON_REMOVAL,
    ),
]
