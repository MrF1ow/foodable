"""main.py: create_app wires the pieces and nothing else."""

import re
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from datetime import timedelta
from pathlib import Path
from typing import Any, cast

import pytest
from fastapi import APIRouter, FastAPI
from fastmcp import FastMCP

from foodable_api.core import db
from foodable_api.core.clock import PARITY_NOW_ENV, ParitySeamError
from foodable_api.core.jobs import CORE_JOBS, Job, Scheduler
from foodable_api.main import create_app
from foodable_api.registry import DOMAINS, Domain
from tests.support.app import make_settings, serving

CADDYFILE = Path(__file__).parents[3] / "deploy" / "Caddyfile"
# The api's own namespaces: Caddy sends everything under them to the api, even a path
# with no route yet (it answers 404 there, which is the api's answer to give).
API_NAMESPACES = ("/api/v1/", "/mcp")


@dataclass
class CaddyNode:
    """One Caddyfile line: its words, and the lines inside its ``{ ... }`` block."""

    args: list[str]
    children: list[CaddyNode] = field(default_factory=lambda: [])


def parse_caddyfile(text: str) -> CaddyNode:
    """The Caddyfile as a tree. A word that is exactly ``{`` or ``}`` opens or closes
    a block; ``{$VAR:default}`` inside a word is a placeholder, not a block."""
    root = CaddyNode([])
    stack = [root]
    for raw in text.splitlines():
        words = re.sub(r"(^|\s)#.*$", "", raw).split()
        if not words:
            continue
        if words == ["}"]:
            assert len(stack) > 1, "deploy/Caddyfile closes a block it never opened"
            stack.pop()
            continue
        if words[-1] == "{":
            node = CaddyNode(words[:-1])
            stack[-1].children.append(node)
            stack.append(node)
        else:
            stack[-1].children.append(CaddyNode(words))
    assert len(stack) == 1, "deploy/Caddyfile leaves a block open"
    return root


def named_matchers(node: CaddyNode, found: dict[str, list[str]]) -> None:
    """Every ``@name`` matcher's paths, as one line (``@api path /a /b``) or a block
    (``@api { path /a }``), several lines adding up. A matcher with no ``path`` (a
    ``not path``, a header) can match any path, so it counts as ``*``."""
    for child in node.children:
        head = child.args[:1]
        if head and head[0].startswith("@"):
            paths = found.setdefault(head[0], [])
            lines = [child.args[1:]] if len(child.args) > 1 else []
            lines += [grand.args for grand in child.children]
            wanted = [line[1:] for line in lines if line[:1] == ["path"]]
            paths.extend(p for line in wanted for p in line)
            if not wanted:
                paths.append("*")
        else:
            named_matchers(child, found)


def is_matcher(word: str) -> bool:
    return word.startswith(("@", "/", "*"))


def reaches_api(node: CaddyNode) -> bool:
    """Whether a ``reverse_proxy`` line sends to the api upstream, on its own line or
    through a ``to`` line in its block."""
    words = node.args + [
        w for c in node.children if c.args[:1] == ["to"] for w in c.args
    ]
    return any("API_UPSTREAM" in word for word in words)


def collect_api_paths(
    node: CaddyNode,
    matchers: dict[str, list[str]],
    scope: list[str],
    found: list[str],
) -> None:
    for child in node.children:
        head, rest = child.args[:1], child.args[1:]
        own: list[str] = []
        if rest and is_matcher(rest[0]):
            if rest[0].startswith("@"):
                assert rest[0] in matchers, f"deploy/Caddyfile never defines {rest[0]}"
                own = matchers[rest[0]]
            else:
                own = [rest[0]]
        if head == ["reverse_proxy"]:
            if reaches_api(child):
                found.extend(p for p in own or scope or ["*"] if p not in found)
        elif head and head[0].startswith("@"):
            continue
        else:
            inner = own if head in (["handle"], ["handle_path"], ["route"]) else scope
            collect_api_paths(child, matchers, inner or scope, found)


def caddy_api_paths(text: str | None = None) -> list[str]:
    """Every path pattern the Caddyfile sends to the api upstream, wherever it routes
    it: ``handle @name``, ``handle /path``, ``route``, a ``reverse_proxy`` with its own
    matcher, or an unmatched one (``*``)."""
    source = text if text is not None else CADDYFILE.read_text(encoding="utf-8")
    tree = parse_caddyfile(source)
    matchers: dict[str, list[str]] = {}
    named_matchers(tree, matchers)
    found: list[str] = []
    collect_api_paths(tree, matchers, [], found)
    return found


def test_a_parity_variable_in_a_production_app_stops_the_boot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(PARITY_NOW_ENV, "2026-11-30T09:00:00.000Z")
    with pytest.raises(ParitySeamError, match=PARITY_NOW_ENV):
        create_app(make_settings(APP_ENV="production"))
    # Under test it is the seam doing its job.
    create_app(make_settings(APP_ENV="test"))


def test_the_registry_lists_the_domains_ported_so_far() -> None:
    # flags first, then the rest, one line each.
    assert [domain.name for domain in DOMAINS] == [
        "flags",
        "profile",
        "rules",
        "settings",
        "water",
        "weight",
        "foods",
        "nutrition",
        "goals",
        "kitchen",
        "recipes",
        "notices",
        "agent",
        "household",
    ]


async def test_the_deploy_schedules_every_sweep_with_its_ts_interval() -> None:
    """Every job TS's timers run, each with its interval and first run as TS
    has them (a ``setInterval`` with no first run waits one interval), and each
    behind its own ``job:<name>`` lock."""
    jobs = [*CORE_JOBS, *(job for domain in DOMAINS for job in domain.jobs)]
    assert {
        j.name: (j.every.total_seconds(), j.first_after.total_seconds()) for j in jobs
    } == {
        "agent-action-purge": (15 * 60, 60),
        "login-session-sweep": (10 * 60, 10 * 60),
        "site-session-sweep": (10 * 60, 10 * 60),
        "rate-limit-sweep": (10 * 60, 10 * 60),
        "export-sweep": (10 * 60, 10 * 60),
        "restock-runner": (15 * 60, 15 * 60),
        "recipe-draft-sweep": (24 * 60 * 60, 60),
        "recipe-fetch-memory-sweep": (24 * 60 * 60, 60),
        "recipe-fallback-resnapshot": (24 * 60 * 60, 2 * 60),
        "notification-sweep": (60 * 60, 60),
    }
    app = create_app(make_settings())
    async with serving(app):
        names = [t.get_name() for t in app.state.scheduler._tasks]  # pyright: ignore[reportPrivateUsage]
    assert names == [f"job:{j.name}" for j in jobs]


async def test_the_lifespan_installs_the_pools_and_takes_them_away() -> None:
    app = create_app(make_settings())
    db.uninstall()
    async with serving(app):
        assert db.current_pools() is app.state.pools
    try:
        db.current_pools()
    except RuntimeError:
        pass
    else:
        raise AssertionError("the pools outlived the app")


async def test_a_domain_adds_its_router_and_its_tools() -> None:
    router = APIRouter(prefix="/api/v1/things", tags=["things"])
    registered: list[FastMCP] = []

    @router.get("", operation_id="things_list_things")
    async def list_things() -> list[str]:  # pyright: ignore[reportUnusedFunction]
        return ["a"]

    domain = Domain(
        name="things", router=router, register_tools=lambda mcp: registered.append(mcp)
    )
    app = create_app(make_settings(), domains=[domain])
    async with serving(app) as client:
        assert (await client.get("/api/v1/things")).json() == ["a"]
    assert len(registered) == 1


async def test_the_lifespan_runs_the_core_jobs_and_every_domain_s_jobs() -> None:
    ran: list[str] = []

    async def sweep() -> None:
        ran.append("sweep")

    job = Job(
        "things-sweep",
        every=timedelta(hours=1),
        first_after=timedelta(hours=1),
        run=sweep,
    )
    app = create_app(make_settings(), domains=[Domain(name="things", jobs=(job,))])
    async with serving(app):
        scheduler = app.state.scheduler
        assert isinstance(scheduler, Scheduler)
        assert [t.get_name() for t in scheduler._tasks] == [  # pyright: ignore[reportPrivateUsage]
            *(f"job:{j.name}" for j in CORE_JOBS),
            "job:things-sweep",
        ]
        # Nothing is due yet: no job ran, and no lock connection was opened.
        assert ran == []
        assert scheduler._connection is None  # pyright: ignore[reportPrivateUsage]
    assert scheduler._tasks == []  # pyright: ignore[reportPrivateUsage]


async def test_with_foodable_jobs_off_the_lifespan_starts_no_job() -> None:
    # The cutover's prepare stage runs the new api beside the old server, which still
    # runs its own sweeps and restock: two runners must never share the database.
    app = create_app(make_settings(FOODABLE_JOBS="off"))
    async with serving(app):
        scheduler = app.state.scheduler
        assert isinstance(scheduler, Scheduler)
        assert scheduler._tasks == []  # pyright: ignore[reportPrivateUsage]


async def test_a_domain_without_jobs_adds_none() -> None:
    assert Domain(name="things").jobs == ()
    app = create_app(make_settings(), domains=[])
    async with serving(app):
        names = [t.get_name() for t in app.state.scheduler._tasks]
        assert names == [f"job:{j.name}" for j in CORE_JOBS]


async def test_the_openapi_document_exists_off_production_and_not_in_it() -> None:
    local = create_app(make_settings(APP_ENV="local"))
    production = create_app(make_settings(APP_ENV="production"))
    async with serving(local) as client:
        assert (await client.get("/api/v1/openapi.json")).status_code == 200
        # no docs page: it loads scripts the content security policy forbids
        assert (await client.get("/api/v1/docs")).status_code == 404
    async with serving(production) as client:
        for path in ("/api/v1/openapi.json", "/api/v1/docs", "/docs", "/redoc"):
            res = await client.get(path)
            assert res.status_code == 404, path
            assert res.headers["content-type"] == "application/problem+json"


# The core's documented operations: health, sign-in, the viewer and flags.
P5_OPERATIONS = [
    "/api/v1/flags",
    "/api/v1/flags/{name}",
    "/api/v1/me",
    "/api/v1/me/sessions/revoke-all",
    "/auth/login",
    "/auth/login-sessions",
    "/auth/login-sessions/{session_id}",
    "/auth/logout",
    "/auth/signup",
    "/healthz",
    "/readyz",
]

# What the first domains add: profile, rules, settings, water and weight.
P7_OPERATIONS = [
    "/api/v1/profile/profiles/me",
    "/api/v1/rules",
    "/api/v1/rules/members/{user_id}/allergens",
    "/api/v1/rules/members/{user_id}/dislikes",
    "/api/v1/rules/members/{user_id}/rules",
    "/api/v1/rules/members/{user_id}/{kind}/{row_id}",
    "/api/v1/rules/stores/{store_id}/rules",
    "/api/v1/settings/notification-settings",
    "/api/v1/settings/notification-settings/{kind}",
    "/api/v1/water/entries",
    "/api/v1/water/entries/{entry_id}",
    "/api/v1/weight/entries",
    "/api/v1/weight/entries/{entry_id}",
]

# What the household domain adds.
P8_OPERATIONS = [
    "/api/v1/household",
    "/api/v1/household/agent-permissions",
    "/api/v1/household/ai-connections",
    "/api/v1/household/ai-connections/{client_id}",
    "/api/v1/household/avatars/me",
    "/api/v1/household/avatars/{user_id}",
    "/api/v1/household/invites",
    "/api/v1/household/invites/{invite_id}",
    "/api/v1/household/members",
    "/api/v1/household/members/me",
    "/api/v1/household/members/{user_id}",
    "/api/v1/household/members/{user_id}/make-owner",
    "/api/v1/household/members/{user_id}/role",
    "/api/v1/household/settings",
    "/api/v1/household/social-readers/{reader}",
    "/api/v1/household/tokens",
]

# What the foods domain adds.
P9_OPERATIONS = [
    "/api/v1/foods/barcodes/{barcode}/score",
    "/api/v1/foods/foods",
    "/api/v1/foods/foods/{food_id}",
    "/api/v1/foods/foods/{food_id}/score",
    "/api/v1/foods/foods/{food_id}/usual-product",
    "/api/v1/foods/matches",
    "/api/v1/foods/usuals",
]

# What the nutrition and goals domains add.
P10_OPERATIONS = [
    "/api/v1/goals/daily-goals/me",
    "/api/v1/nutrition/day-totals",
    "/api/v1/nutrition/meals",
    "/api/v1/nutrition/meals/{meal_id}",
]

# What the kitchen domain adds: 12 paths, 18 operations.
P11_OPERATIONS = [
    "/api/v1/kitchen/fridge-items",
    "/api/v1/kitchen/fridge-items/{item_id}",
    "/api/v1/kitchen/fridge-items/{item_id}/discard",
    "/api/v1/kitchen/fridge-items/{item_id}/eat",
    "/api/v1/kitchen/fridge-locations",
    "/api/v1/kitchen/grocery-lines",
    "/api/v1/kitchen/grocery-lines/clear-checked",
    "/api/v1/kitchen/grocery-lines/put-away",
    "/api/v1/kitchen/grocery-lines/{line_id}",
    "/api/v1/kitchen/grocery-lines/{line_id}/put-away",
    "/api/v1/kitchen/stores",
    "/api/v1/kitchen/stores/{store_id}",
]

# What the recipes domain adds: 22 paths, 28 operations (P12_METHODS).
P12_OPERATIONS = [
    "/api/v1/recipes/imports/shared",
    "/api/v1/recipes/imports/text",
    "/api/v1/recipes/imports/url",
    "/api/v1/recipes/recipes",
    "/api/v1/recipes/recipes/{recipe_id}",
    "/api/v1/recipes/recipes/{recipe_id}/cook",
    "/api/v1/recipes/recipes/{recipe_id}/draft",
    "/api/v1/recipes/recipes/{recipe_id}/grocery",
    "/api/v1/recipes/recipes/{recipe_id}/ingredients",
    "/api/v1/recipes/recipes/{recipe_id}/foods/{food_id}/grocery",
    "/api/v1/recipes/recipes/{recipe_id}/ingredients/{ingredient_id}",
    "/api/v1/recipes/recipes/{recipe_id}/portions/me",
    "/api/v1/recipes/recipes/{recipe_id}/save",
    "/api/v1/recipes/recipes/{recipe_id}/variants/me",
    "/api/v1/recipes/recipes/{recipe_id}/variants/me/changes",
    "/api/v1/recipes/recipes/{recipe_id}/versions",
    "/api/v1/recipes/recipes/{recipe_id}/versions/align",
    "/api/v1/recipes/recipes/{recipe_id}/versions/{user_id}/reset",
    "/api/v1/recipes/share-views/{token}",
    "/api/v1/recipes/share-views/{token}/document",
    "/api/v1/recipes/share-links",
    "/api/v1/recipes/share-links/{link_id}",
]
P12_METHODS = 28

# What the notices and exports add: the inbox and the one-tap notice actions (notices), the
# AI-connections list and undo (agent), and Settings > Export (nutrition).
P13_OPERATIONS = [
    "/api/v1/agent/actions",
    "/api/v1/agent/actions/{action_id}/undo",
    "/api/v1/notices/marks/dismiss",
    "/api/v1/notices/notices/{code}/act",
    "/api/v1/notices/notifications",
    "/api/v1/notices/notifications/read",
    "/api/v1/notices/notifications/{notification_id}/dismiss",
    "/api/v1/notices/notifications/{notification_id}/snooze",
    "/api/v1/nutrition/exports",
]

# What the rewired Settings pages needed that no tool had: a goal day's
# override listed and cleared, and one nutrient's switch.
P15_OPERATIONS = [
    "/api/v1/goals/daily-goals/me/days",
    "/api/v1/goals/daily-goals/me/days/{date}",
    "/api/v1/profile/profiles/me/hidden-nutrients/{nutrient}",
    # The composite reads of the Settings pages.
    "/api/v1/views/settings",
    "/api/v1/views/settings/ai-connections",
    "/api/v1/views/settings/goals",
    "/api/v1/views/settings/household",
    "/api/v1/views/settings/household/invites",
]

# What the Kitchen pages add: the stores, sections, places and Usuals
# writes, the raw rows the web composes, the product page, barcodes, Possible
# duplicates and Saved's bulk delete, and the Kitchen's composite reads.
P16_OPERATIONS = [
    "/api/v1/foods/barcode-foods",
    "/api/v1/foods/barcode-opens",
    "/api/v1/foods/food-rows",
    "/api/v1/foods/foods/{food_id}/product-page",
    "/api/v1/foods/foods/{food_id}/products",
    "/api/v1/foods/foods/{food_id}/products/{product_id}",
    "/api/v1/foods/foods/{food_id}/restock-schedule",
    "/api/v1/foods/merges",
    "/api/v1/foods/pair-merges",
    "/api/v1/foods/possible-duplicates",
    "/api/v1/foods/saved-archives",
    "/api/v1/foods/scans",
    "/api/v1/foods/score-settings/me",
    "/api/v1/foods/usuals/{food_id}",
    "/api/v1/kitchen/fridge-items/{item_id}/freeze",
    "/api/v1/kitchen/fridge-items/{item_id}/grocery-lines",
    "/api/v1/kitchen/fridge-locations/{location_id}",
    "/api/v1/kitchen/fridge-rows",
    "/api/v1/kitchen/grocery-rows",
    "/api/v1/kitchen/store-preferences",
    "/api/v1/kitchen/stores/reorder",
    "/api/v1/kitchen/stores/{store_id}/sections",
    "/api/v1/kitchen/stores/{store_id}/sections/reorder",
    "/api/v1/kitchen/stores/{store_id}/sections/{section_id}",
    "/api/v1/notices/dismissals",
    "/api/v1/notices/possible-duplicates/keep-separate",
    "/api/v1/views/kitchen-pages/fridge",
    "/api/v1/views/kitchen-pages/groceries",
    "/api/v1/views/kitchen-pages/products/{food_id}",
    "/api/v1/views/kitchen-pages/usuals",
    "/api/v1/views/settings/places",
    "/api/v1/views/settings/possible-duplicates",
    "/api/v1/views/settings/saved",
    "/api/v1/views/settings/stores",
]

P17_OPERATIONS = [
    "/api/v1/recipes/fetch-refusals",
    "/api/v1/recipes/recipe-rows",
    "/api/v1/recipes/recipes/{recipe_id}/favourites/me",
    "/api/v1/recipes/recipes/{recipe_id}/mention-dismissals",
    "/api/v1/recipes/recipes/{recipe_id}/mention-ingredients",
    "/api/v1/recipes/recipes/{recipe_id}/unresolved-lines/drop",
    "/api/v1/recipes/recipes/{recipe_id}/unresolved-lines/resolve",
    "/api/v1/views/recipe-pages/list",
    "/api/v1/views/recipe-pages/recipes/{recipe_id}",
    "/api/v1/views/settings/shared-links",
]

# A recipe logged for people, who has it today, and the foods logged days lack: one
# method each.
RECIPE_LOG_OPERATIONS = [
    "/api/v1/recipes/missing-foods",
    "/api/v1/recipes/missing-foods/grocery",
    "/api/v1/recipes/recipes/{recipe_id}/eaten",
    "/api/v1/recipes/recipes/{recipe_id}/log",
]

# The export download a signed link names: at the root, out of the contract.
P13_ROOT_ROUTES = [("GET", "/exports/{token}")]

# The OAuth and discovery routes, at the root and left out of the contract: agents
# speak OAuth to them, not the generated client.
P5_ROOT_ROUTES = [
    ("POST", "/register"),
    ("GET", "/authorize"),
    ("POST", "/approve"),
    ("POST", "/token"),
    ("GET", "/.well-known/oauth-protected-resource"),
    ("GET", "/.well-known/oauth-protected-resource/mcp"),
    ("GET", "/mcp/.well-known/oauth-protected-resource"),
    ("GET", "/.well-known/oauth-authorization-server"),
    ("GET", "/.well-known/oauth-authorization-server/mcp"),
    ("GET", "/mcp/.well-known/oauth-authorization-server"),
]


# The kitchen's 30 operations on its 22 paths: the tools' 18 on 12, and the pages'
# (freeze, add to the list, a place's and a store's delete, the store and section
# writes, the raw rows).
KITCHEN_METHODS = 30


def test_the_kitchen_serves_22_paths_and_30_operations() -> None:
    paths = create_app(make_settings(APP_ENV="production")).openapi()["paths"]
    kitchen = {p: ops for p, ops in paths.items() if p.startswith("/api/v1/kitchen/")}
    p16 = [p for p in P16_OPERATIONS if p.startswith("/api/v1/kitchen/")]
    assert len(kitchen) == len(P11_OPERATIONS) + len(p16) == 22
    assert sum(len(ops) for ops in kitchen.values()) == KITCHEN_METHODS


# The recipe pages' operations (the raw rows, the star, the mention and unresolved-line
# writes, the refusals clear): one method each.
P17_RECIPE_METHODS = 8


def test_the_recipes_domain_serves_33_paths_and_40_operations() -> None:
    paths = create_app(make_settings(APP_ENV="production")).openapi()["paths"]
    recipes = {p: ops for p, ops in paths.items() if p.startswith("/api/v1/recipes/")}
    p17 = [p for p in P17_OPERATIONS if p.startswith("/api/v1/recipes/")]
    assert len(recipes) == len(P12_OPERATIONS) + len(p17) + len(RECIPE_LOG_OPERATIONS)
    assert len(recipes) == 33
    assert sum(len(ops) for ops in recipes.values()) == (
        P12_METHODS + P17_RECIPE_METHODS + len(RECIPE_LOG_OPERATIONS)
    )


# The Today, Log and Trends operations: the reads the web's Today, Log, Trends, notifications and score
# pages need, the barcode resolutions and the log sheet's writes.
P18_OPERATIONS = [
    "/api/v1/foods/barcode-resolutions",
    "/api/v1/foods/score-settings/household",
    "/api/v1/nutrition/meals/{meal_id}/again",
    "/api/v1/nutrition/meals/{meal_id}/sheet-edit",
    "/api/v1/views/app-pages/shell",
    "/api/v1/views/log-pages/search",
    "/api/v1/views/log-pages/search/off",
    "/api/v1/views/log-pages/today",
    "/api/v1/views/notifications",
    "/api/v1/views/settings/score",
    "/api/v1/views/trends",
]


# A plain food's ingredient: the search of the taxonomy and the person's choice.
INGREDIENT_OPERATIONS = [
    "/api/v1/foods/concepts",
    "/api/v1/foods/foods/{food_id}/concept",
]


def test_the_api_serves_the_ported_operations_and_nothing_more() -> None:
    app = create_app(make_settings(APP_ENV="production"))
    assert sorted(app.openapi()["paths"]) == sorted(
        P5_OPERATIONS
        + P7_OPERATIONS
        + P8_OPERATIONS
        + P9_OPERATIONS
        + P10_OPERATIONS
        + P11_OPERATIONS
        + P12_OPERATIONS
        + P13_OPERATIONS
        + P15_OPERATIONS
        + P16_OPERATIONS
        + P17_OPERATIONS
        + P18_OPERATIONS
        + INGREDIENT_OPERATIONS
        + RECIPE_LOG_OPERATIONS
    )


def test_the_oauth_and_discovery_routes_sit_at_the_root() -> None:
    served = {
        (method, path)
        for path, methods in served_routes(create_app(make_settings()))
        for method in methods
    }
    assert [r for r in P5_ROOT_ROUTES + P13_ROOT_ROUTES if r not in served] == []


def served_routes(app: FastAPI) -> list[tuple[str, frozenset[str]]]:
    """Every route the app answers, as ``(path, methods)``, included routers opened.

    FastAPI 0.165 keeps an included router as one entry of ``app.router.routes``
    (``_IncludedRouter``) and resolves its routes on demand; this reads them the way the
    router does, through ``effective_route_contexts``.
    """
    found: list[tuple[str, frozenset[str]]] = []
    for route in app.router.routes:
        contexts = cast(
            "Callable[[], Iterable[Any]] | None",
            getattr(route, "effective_route_contexts", None),
        )
        entries: list[Any] = [route] if contexts is None else list(contexts())
        for entry in entries:
            original: Any = getattr(entry, "original_route", entry)
            methods: set[str] = set(getattr(original, "methods", None) or ())
            found.append((str(getattr(entry, "path", "")), frozenset(methods)))
    return found


def unserved_api_paths(patterns: list[str]) -> list[str]:
    """The patterns Caddy sends to the api that the api has no route for."""
    served = [path for path, _ in served_routes(create_app(make_settings()))]
    unserved: list[str] = []
    for pattern in patterns:
        if any(
            pattern.startswith(ns) or pattern == ns.rstrip("/") for ns in API_NAMESPACES
        ):
            continue
        if pattern.endswith("/*"):
            prefix = pattern.removesuffix("*")
            if not any(path.startswith(prefix) for path in served):
                unserved.append(pattern)
        elif pattern not in served:
            unserved.append(pattern)
    return unserved


def test_caddy_sends_the_api_only_paths_it_serves_now() -> None:
    # The strangler order: a path moves to the api with the change that ports it
    # and stays on the web until then. Sending a path here before the api serves it
    # breaks sign-in on the reference stack.
    patterns = caddy_api_paths()
    assert patterns, "no path reaches the api upstream"
    unserved = unserved_api_paths(patterns)
    assert unserved == [], (
        f"Caddy sends {unserved} to the api, which has no route for them: "
        "leave them on the web until the phase that ports them"
    )


def test_the_caddy_guard_sees_the_paths_it_exists_for() -> None:
    patterns = caddy_api_paths()
    for path in (
        "/mcp",
        "/api/v1/*",
        "/auth/*",
        "/register",
        "/token",
        "/.well-known/*",
        # The api's (export downloads).
        "/exports/*",
        # The api's: the consent, and the web's /login form posts here.
        "/authorize",
        "/approve",
    ):
        assert path in patterns, path
    # The sign-in page itself stays the web's.
    assert "/login" not in patterns


SITE = """
:{$PORT:8080} {
	@api path /mcp /mcp/* /api/v1/*
	%s
	handle @api {
		reverse_proxy {$API_UPSTREAM:api:8080} {
			flush_interval -1
		}
	}
	handle {
		reverse_proxy {$WEB_UPSTREAM:web:8080}
	}
}
"""


def test_the_caddy_guard_finds_a_path_routed_by_its_own_handle_block() -> None:
    text = SITE % "handle /s/* {\n\t\treverse_proxy {$API_UPSTREAM:api:8080}\n\t}"
    assert caddy_api_paths(text) == ["/s/*", "/mcp", "/mcp/*", "/api/v1/*"]
    # The api serves no /s/* (share links stay on the web): the guard refuses it.
    assert unserved_api_paths(caddy_api_paths(text)) == ["/s/*"]


def test_the_caddy_guard_adds_up_every_line_of_a_matcher_and_its_block_form() -> None:
    second_line = SITE % "@api path /approve"
    assert caddy_api_paths(second_line) == ["/mcp", "/mcp/*", "/api/v1/*", "/approve"]
    block_form = SITE % "@api {\n\t\tpath /token\n\t}"
    assert caddy_api_paths(block_form) == ["/mcp", "/mcp/*", "/api/v1/*", "/token"]


def test_the_caddy_guard_follows_a_route_and_a_second_site() -> None:
    routed = (
        SITE
        % "@auth path /auth/*\n\troute @auth {\n\t\treverse_proxy {$API_UPSTREAM}\n\t}"
    )
    assert sorted(caddy_api_paths(routed)) == sorted(
        ["/mcp", "/mcp/*", "/api/v1/*", "/auth/*"]
    )
    second_site = SITE % "" + ":9090 {\n\treverse_proxy /register {$API_UPSTREAM}\n}\n"
    assert sorted(caddy_api_paths(second_site)) == sorted(
        ["/mcp", "/mcp/*", "/api/v1/*", "/register"]
    )


def test_the_caddy_guard_refuses_a_matcher_nobody_defined() -> None:
    text = SITE % "handle @ghost {\n\t\treverse_proxy {$API_UPSTREAM}\n\t}"
    with pytest.raises(AssertionError, match="@ghost"):
        caddy_api_paths(text)


def test_the_caddy_guard_finds_a_reverse_proxy_with_its_own_matcher() -> None:
    text = SITE % "reverse_proxy /approve {$API_UPSTREAM:api:8080}"
    assert "/approve" in caddy_api_paths(text)
    text = SITE % "reverse_proxy {\n\t\tto {$API_UPSTREAM:api:8080}\n\t}"
    assert "*" in caddy_api_paths(text)


def test_the_caddy_guard_ignores_what_goes_to_the_web_and_comments() -> None:
    text = SITE % (
        "# handle /approve { reverse_proxy {$API_UPSTREAM} }\n"
        "\thandle /approve {\n\t\treverse_proxy {$WEB_UPSTREAM:web:8080}\n\t}"
    )
    assert caddy_api_paths(text) == ["/mcp", "/mcp/*", "/api/v1/*"]


async def test_a_parity_run_schedules_no_job(monkeypatch: pytest.MonkeyPatch) -> None:
    """A recording's requests are its only writes: under ``FOODABLE_PARITY_RUN=1``
    no sweep runs (the Bun app starts its timers only from ``bun src/index.ts``)."""
    monkeypatch.setenv("FOODABLE_PARITY_RUN", "1")
    app = create_app(make_settings())
    async with serving(app):
        assert app.state.scheduler._tasks == []  # pyright: ignore[reportPrivateUsage]
