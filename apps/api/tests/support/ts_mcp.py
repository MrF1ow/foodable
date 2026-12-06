"""What the TypeScript server's ``/mcp`` answered a raw HTTP request, for the transport
tests that pin the api's answers to it (P14). The TS server is gone (P18): the answers
are the ones recorded at d3bb0311 (``ts_recorded``).

``ts_answers(requests)`` sends each request to the TS app's own ``handleMcp`` (the
SDK's ``createMcpHandler`` behind it) in a ``bun`` child, as the household token, which
builds its server without reading the database, and returns each answer's status,
headers and body. A request is ``RawRequest``: a method, headers and body bytes.

``ts_gate_answers(owner_url, app_url, requests)`` sends them through TS's real
``app`` from ``index.ts`` instead, every middleware and the auth gate in front of
``handleMcp`` included (``banRepeatAuthFailures``, ``authenticateBearer``,
``rateLimit``), on a test's own database, for ``tests/mcp/test_gate.py``.
"""

import base64
import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from tests.support import ts_recorded

_SCRIPT = """
const { Hono } = await import("hono");
const { handleMcp } = await import(process.cwd() + "/src/mcp/server.ts");
const { withActor } = await import(process.cwd() + "/src/db/actor.ts");
const app = new Hono();
app.all("/mcp", (c) => {
    c.set("authContext", { kind: "household", householdId: "h1" });
    return handleMcp(c);
});
const send = (r) =>
    withActor({ kind: "household", householdId: "h1" }, () => app.request(r.url, r.init));
__ANSWER__
"""

_GATE_SCRIPT = """
const { app } = await import(process.cwd() + "/src/index.ts");
const { closeSql } = await import(process.cwd() + "/src/db/sql.ts");
const send = (r) => app.request(r.url, r.init);
try {
__ANSWER__
} finally {
    await closeSql();
}
"""

_ANSWER = """
const input = JSON.parse(await Bun.stdin.text());
const out = [];
for (const r of input) {
    const bytes = r.body === null ? undefined : Buffer.from(r.body, "base64");
    const init = { method: r.method, headers: r.headers, body: bytes };
    if (r.streamed && bytes !== undefined) {
        // No Content-Length: the body arrives in 64 KiB chunks.
        init.body = new ReadableStream({
            start(c) {
                for (let at = 0; at < bytes.length; at += 65536) {
                    c.enqueue(bytes.subarray(at, at + 65536));
                }
                c.close();
            },
        });
        init.duplex = "half";
    }
    const res = await send({ url: r.url, init });
    const headers = {};
    res.headers.forEach((value, name) => { headers[name] = value; });
    out.push({ status: res.status, headers, body: await res.text() });
}
process.stdout.write(JSON.stringify(out));
"""


@dataclass(frozen=True, slots=True)
class RawRequest:
    """One HTTP request to ``/mcp``, as bytes on the wire."""

    method: str = "POST"
    headers: list[tuple[str, str]] = field(default_factory=lambda: [])
    body: bytes | None = None
    url: str = "http://parity.local/mcp"
    # Sent in chunks with no Content-Length.
    streamed: bool = False


@dataclass(frozen=True, slots=True)
class Answer:
    status: int
    headers: dict[str, str]
    body: str

    def json(self) -> Any:
        return json.loads(self.body)


def ts_answers(requests: list[RawRequest]) -> list[Answer]:
    """What TS's ``handleMcp`` answers each request, in order, as the household token."""
    return _answers(_SCRIPT, requests, {})


def ts_gate_answers(
    owner_url: str, app_url: str, requests: list[RawRequest], env: dict[str, str]
) -> list[Answer]:
    """What TS's real app (``index.ts``, every middleware, the auth gate ahead of
    ``/mcp``) answers each request, in order, on the given database. ``env`` is the
    rest of the environment the app needs to load (the session secret and the OAuth
    client)."""
    return _answers(
        _GATE_SCRIPT,
        requests,
        {**env, "DATABASE_URL": owner_url, "DATABASE_APP_URL": app_url},
    )


def ts_gate_access_lines(
    owner_url: str, app_url: str, requests: list[RawRequest], env: dict[str, str]
) -> list[str]:
    """The ``[req]`` access lines TS's real app logs for the requests, in order, as
    ``ts_gate_answers`` sends them."""
    return _run(
        _GATE_SCRIPT,
        requests,
        {**env, "DATABASE_URL": owner_url, "DATABASE_APP_URL": app_url},
    )[1]


def _answers(
    script: str, requests: list[RawRequest], env: dict[str, str]
) -> list[Answer]:
    return _run(script, requests, env)[0]


def _readable(request: dict[str, Any]) -> dict[str, Any]:
    """A request with its body as text when it is UTF-8, so the ids in it key the
    recording by their order (``ts_recorded``)."""
    body = request["body"]
    if body is None:
        return request
    try:
        return {**request, "body": base64.b64decode(body).decode("utf-8")}
    except UnicodeDecodeError:
        return request


def _run(
    script: str, requests: list[RawRequest], env: dict[str, str]
) -> tuple[list[Answer], list[str]]:
    payload = [
        {
            "method": r.method,
            "url": r.url,
            # A repeated header is sent as the one joined value a Request holds.
            "headers": _joined(r.headers),
            "body": None if r.body is None else base64.b64encode(r.body).decode(),
            "streamed": r.streamed,
        }
        for r in requests
    ]
    keyed_env = {k: v for k, v in env.items() if not k.startswith("DATABASE_")}

    def live(folder: Path) -> str:
        return ts_recorded.run_bun(
            script.replace("__ANSWER__", _ANSWER),
            cwd=folder,
            env={"HOME": str(folder), "TZ": "UTC", **env},
            stdin=json.dumps(payload),
        )

    stdout = ts_recorded.answered(
        "ts_mcp",
        [script, payload, keyed_env],
        f"{len(requests)} request(s) to /mcp",
        live,
        db_url=env.get("DATABASE_URL"),
        keyed=[script, [_readable(p) for p in payload], keyed_env],
    )
    # The server logs to stdout too ("[db] ...", "[ban] ..."): the answers are the
    # last line.
    lines = stdout.strip().splitlines()
    answers = json.loads(lines[-1])
    logged = [line for line in lines[:-1] if line.startswith("[req] ")]
    return [Answer(a["status"], a["headers"], a["body"]) for a in answers], logged


def _joined(headers: list[tuple[str, str]]) -> dict[str, str]:
    out: dict[str, str] = {}
    for name, value in headers:
        key = name.lower()
        out[key] = f"{out[key]}, {value}" if key in out else value
    return out
