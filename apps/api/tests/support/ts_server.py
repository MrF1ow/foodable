"""What a few lines of the TypeScript server returned on a test's own database.

The cross-server tests prove that a row one server writes reads back the same through
the other's adapter. ``run_ts`` is what ``body`` (an async function body, given
``src``, ``input`` and ``actor``; ``input.api`` is this checkout's ``apps/api``, outside
the recording's key) returned in a ``bun`` child, as ``actor``, in a clean
directory (no ``.env`` to load) with only the throwaway database's URLs, through JSON.
The TS server is gone (P18): the answer is the one recorded at d3bb0311
(``ts_recorded``), so what the body wrote is not written now.
"""

import json
import shutil
from pathlib import Path
from typing import Any

import pytest

from tests.support import ts_recorded
from tests.support.pg import running_in_ci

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
    def live(folder: Path) -> str:
        return ts_recorded.run_bun(
            _WRAPPER.replace("__BODY__", body),
            cwd=tmp_path,
            env={
                "HOME": str(tmp_path),
                "TZ": "UTC",
                "DATABASE_URL": owner_url,
                "DATABASE_APP_URL": app_url,
                "FOODABLE_CROSS_INPUT": json.dumps(
                    {
                        "src": str(folder / "src"),
                        "api": str(ts_recorded.API_DIR),
                        "actor": actor,
                        **input_,
                    }
                ),
            },
            timeout=120,
        )

    stdout = ts_recorded.answered(
        "run_ts",
        [body, actor, input_],
        ts_recorded.label_of(body),
        live,
        db_url=owner_url,
    )
    return json.loads(stdout.strip().splitlines()[-1])
