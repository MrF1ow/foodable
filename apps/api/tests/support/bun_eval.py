"""What JavaScript answered, for the bun-differential tests of ``core/js_*``.

``bun_eval(body, data)`` is what ``body``, an async function body given ``input``
(``data``, through JSON) and ``server`` (the TS app's directory), returned in a ``bun``
child started in the TS app's directory with no ``.env`` loaded, through JSON. JSON
has no NaN, Infinity or -0: a test that needs them returns ``String(n)``. The TS app
is gone (P18): the answers are the ones recorded at d3bb0311 (``ts_recorded``).
"""

import json
import os
import shutil
import subprocess
import tempfile
from pathlib import Path
from typing import Any

import pytest

from tests.support import ts_recorded
from tests.support.pg import running_in_ci

# Where the TS app sat; its test fixtures now live under apps/web/src/view/lib.
SERVER_DIR = Path(__file__).resolve().parents[3] / "web"

_WRAPPER = """
const input = JSON.parse(await Bun.stdin.text());
const server = __SERVER__;
const run = async () => {
__BODY__
};
process.stdout.write(JSON.stringify(await run()));
"""


def bun_eval(body: str, data: Any = None, *, tz: str = "UTC") -> Any:
    """What ``body`` returned in Bun, with ``TZ`` set to ``tz``."""

    def live(folder: Path) -> str:
        script = _WRAPPER.replace("__SERVER__", json.dumps(str(folder))).replace(
            "__BODY__", body
        )
        return ts_recorded.run_bun(
            script,
            cwd=folder,
            env={"HOME": str(folder), "TZ": tz},
            stdin=json.dumps(data),
        )

    stdout = ts_recorded.answered(
        "bun_eval", [body, data, tz], ts_recorded.label_of(body), live
    )
    return json.loads(stdout)


# The web app this checkout ships (apps/web): its modules are still here to run.
WEB_DIR = Path(__file__).resolve().parents[3] / "web"

_LIVE_WRAPPER = """
const input = JSON.parse(await Bun.stdin.text());
const web = __WEB__;
const run = async () => {
__BODY__
};
process.stdout.write(JSON.stringify(await run()));
"""


def bun_live(body: str, data: Any = None) -> Any:
    """What ``body`` returns in Bun now, given ``input`` (``data``) and ``web`` (this
    checkout's ``apps/web``): for code the web still ships, such as the CSV parser
    the import widget inlines, which a recording would freeze. Never recorded."""
    found = shutil.which("bun")
    if found is None:
        if running_in_ci():
            pytest.fail("bun is needed to run the web's own modules")
        pytest.skip("bun is not installed")
    script = _LIVE_WRAPPER.replace("__WEB__", json.dumps(str(WEB_DIR))).replace(
        "__BODY__", body
    )
    with tempfile.TemporaryDirectory() as home:
        done = subprocess.run(
            [found, "--no-env-file", "-e", script],
            cwd=WEB_DIR,
            env={"PATH": os.environ.get("PATH", ""), "HOME": home, "TZ": "UTC"},
            input=json.dumps(data),
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)
