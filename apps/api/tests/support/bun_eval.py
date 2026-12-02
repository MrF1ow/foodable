"""Ask Bun what JavaScript answers, for the bun-differential tests of ``core/js_*``.

``bun_eval(body, data)`` runs ``body``, an async function body given ``input``
(``data``, through JSON on stdin) and ``server`` (the TS app's directory), in a
``bun`` child started in the TS app's directory (so ``import("zod")`` is the app's
zod) with no ``.env`` loaded, and returns what it returns, through JSON. JSON has
no NaN, Infinity or -0: a test that needs them returns ``String(n)``.
"""

import json
import os
import subprocess
from typing import Any

from tests.support.ts_server import SERVER_SRC, bun_or_skip

SERVER_DIR = SERVER_SRC.parent

_WRAPPER = """
const input = JSON.parse(await Bun.stdin.text());
const server = __SERVER__;
const run = async () => {
__BODY__
};
process.stdout.write(JSON.stringify(await run()));
"""


def bun_eval(body: str, data: Any = None, *, tz: str = "UTC") -> Any:
    """What ``body`` returns in Bun, with ``TZ`` set to ``tz``."""
    bun = bun_or_skip()
    script = _WRAPPER.replace("__SERVER__", json.dumps(str(SERVER_DIR))).replace(
        "__BODY__", body
    )
    done = subprocess.run(
        [bun, "--no-env-file", "-e", script],
        cwd=SERVER_DIR,
        env={
            "PATH": os.environ.get("PATH", ""),
            "HOME": os.environ.get("HOME", ""),
            "TZ": tz,
        },
        input=json.dumps(data),
        capture_output=True,
        text=True,
        timeout=300,
        check=False,
    )
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)
