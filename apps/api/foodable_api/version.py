"""The version: read from the root package.json, the only place it lives."""

import json
from functools import cache
from pathlib import Path
from typing import Any, cast

ROOT_PACKAGE_NAME = "foodable"


def _read(manifest: Path) -> dict[str, Any] | None:
    try:
        data: Any = json.loads(manifest.read_text(encoding="utf-8"))
    except OSError, ValueError:
        return None
    return cast(dict[str, Any], data) if isinstance(data, dict) else None


@cache
def repo_root() -> Path:
    """The directory holding the root package.json (the repo, or /app in the image)."""
    for parent in Path(__file__).resolve().parents:
        data = _read(parent / "package.json")
        if data is not None and data.get("name") == ROOT_PACKAGE_NAME:
            return parent
    raise RuntimeError(
        f'no package.json named "{ROOT_PACKAGE_NAME}" above {Path(__file__).parent}'
    )


@cache
def version() -> str:
    data = _read(repo_root() / "package.json")
    value = data.get("version") if data is not None else None
    if not isinstance(value, str):
        raise TypeError("the root package.json has no string version")
    return value
