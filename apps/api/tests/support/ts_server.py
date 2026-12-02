"""Run a few lines of the TypeScript server against a test's own database.

The cross-server tests prove that a row one server writes reads back the same through
the other's adapter. ``run_ts`` runs ``body`` (an async function body, given ``src``,
``input`` and ``actor``) in a ``bun`` child, as ``actor``, in a clean directory (no
``.env`` to load) with only the throwaway database's URLs, and returns what it
returns, through JSON.
"""

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from tests.support.pg import running_in_ci

SERVER_SRC = Path(__file__).resolve().parents[3] / "server" / "src"

_WRAPPER = """
const input = JSON.parse(process.env.FOODABLE_CROSS_INPUT);
const src = input.src;
const actor = input.actor;
const { withActor } = await import(src + "/db/actor.ts");
const { closeSql } = await import(src + "/db/sql.ts");
let out;
try {
    out = await withActor(actor, async () => {
__BODY__
    });
} finally {
    await closeSql();
}
console.log(JSON.stringify(out ?? null));
"""


def bun_or_skip() -> str:
    found = shutil.which("bun")
    if found is None:
        if running_in_ci():
            pytest.fail("bun is needed for the cross-server tests")
        pytest.skip("bun is not installed")
    return found


def user_actor(user_id: str, household_id: str | None) -> dict[str, Any]:
    return {"kind": "user", "userId": user_id, "householdId": household_id}


def run_ts(
    owner_url: str,
    app_url: str,
    tmp_path: Path,
    body: str,
    *,
    actor: dict[str, Any],
    **input_: Any,
) -> Any:
    bun = bun_or_skip()
    env = {
        "PATH": os.environ.get("PATH", ""),
        "HOME": os.environ.get("HOME", str(tmp_path)),
        "TZ": "UTC",
        "DATABASE_URL": owner_url,
        "DATABASE_APP_URL": app_url,
        "FOODABLE_CROSS_INPUT": json.dumps(
            {"src": str(SERVER_SRC), "actor": actor, **input_}
        ),
    }
    done = subprocess.run(
        [bun, "--no-env-file", "-e", _WRAPPER.replace("__BODY__", body)],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout.strip().splitlines()[-1])
