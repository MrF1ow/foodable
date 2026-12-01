"""The I19 naming rules the api's own names must keep (Q80).

Error codes are snake_case; flag and job names kebab-case; an operationId is
``<domain>_<verb>_<resource>`` in snake_case; an ``/api/v1`` path is kebab-case with
plural resources. File and folder names are checked by
``scripts/conventions/naming.test.ts``; these are the names inside the code, checked by
``tests/core/test_naming.py`` over the registry and the app's OpenAPI document.
"""

import re

SNAKE = re.compile(r"[a-z][a-z0-9]*(_[a-z0-9]+)*")
KEBAB = re.compile(r"[a-z0-9]+(-[a-z0-9]+)*")
OPERATION_ID = re.compile(r"[a-z][a-z0-9]*(_[a-z0-9]+){2,}")
API_PREFIX = "/api/v1/"

# Singular on purpose: the viewer (I5) and the one household a viewer creates (Q68).
SINGULAR_SEGMENTS = frozenset({"me", "household"})


def error_code_problem(code: str) -> str | None:
    return None if SNAKE.fullmatch(code) else f"error code {code!r} is not snake_case"


def kebab_name_problem(kind: str, name: str) -> str | None:
    return None if KEBAB.fullmatch(name) else f"{kind} {name!r} is not kebab-case"


def operation_id_problem(operation_id: str) -> str | None:
    if OPERATION_ID.fullmatch(operation_id):
        return None
    return f"operationId {operation_id!r} is not <domain>_<verb>_<resource>"


def _is_param(segment: str) -> bool:
    return segment.startswith("{") and segment.endswith("}")


def api_path_problem(path: str) -> str | None:
    """Why an ``/api/v1`` path breaks I8/I19, or ``None``.

    The shape is ``/api/v1/<domain>/<resources>[/{id}[/<action>]]``. Every literal
    segment is kebab-case. The domain (the first segment) is a name, not a resource;
    the segment after it is the resource, and so is any literal right before a
    ``{param}`` (``/api/v1/flags/{name}``): those are plural. Any other literal is an
    action (``revoke-all``, ``move``).
    """
    if not path.startswith(API_PREFIX):
        return None
    segments = path.removeprefix(API_PREFIX).split("/")
    for index, segment in enumerate(segments):
        if _is_param(segment):
            continue
        if not KEBAB.fullmatch(segment):
            return f"{path}: segment {segment!r} is not kebab-case"
        after = segments[index + 1] if index + 1 < len(segments) else None
        names_resource = index == 1 or (after is not None and _is_param(after))
        if (
            names_resource
            and segment not in SINGULAR_SEGMENTS
            and not segment.endswith("s")
        ):
            return f"{path}: resource {segment!r} is not plural"
    return None
