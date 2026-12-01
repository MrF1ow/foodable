"""version.py: the version lives only in the root package.json."""

import json
import re
import tomllib
from pathlib import Path

from foodable_api.version import repo_root, version

ROOT = Path(__file__).parent.parent.parent.parent


def test_the_repo_root_is_the_folder_with_the_root_package_json() -> None:
    assert repo_root() == ROOT
    assert json.loads((ROOT / "package.json").read_text())["name"] == "foodable"


def test_the_version_is_the_root_package_jsons() -> None:
    expected = json.loads((ROOT / "package.json").read_text())["version"]
    assert version() == expected
    assert re.fullmatch(r"\d+\.\d+\.\d+", version())


def test_pyproject_carries_no_release_version_of_its_own() -> None:
    # A release bumps the root package.json only; pyproject's is a placeholder.
    pyproject = tomllib.loads((ROOT / "apps" / "api" / "pyproject.toml").read_text())
    assert pyproject["project"]["version"] == "0.0.0"
