"""``packages/widgets/dist``, built once per test session (P14).

The api serves each ``ui://`` resource from the file ``bun run widgets:build``
writes; the tests that read one build it first with ``built_widgets()``.
"""

import os
import subprocess
from functools import cache
from pathlib import Path

from foodable_api.version import repo_root
from tests.support.ts_server import bun_or_skip

WIDGETS_DIST = repo_root() / "packages" / "widgets" / "dist"


@cache
def _build(bun: str) -> Path:
    done = subprocess.run(
        [bun, "--no-env-file", "build.ts"],
        cwd=repo_root() / "packages" / "widgets",
        env={"PATH": os.environ.get("PATH", ""), "HOME": os.environ.get("HOME", "")},
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return WIDGETS_DIST


def built_widgets() -> Path:
    """The dist folder, built from the current sources (once per session)."""
    return _build(bun_or_skip())
