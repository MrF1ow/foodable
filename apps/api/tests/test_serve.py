"""serve.py: ``python -m foodable_api.serve`` binds ``::`` and ``PORT`` (Q60)."""

import os
import signal
import socket
import subprocess
import sys
import time
from collections.abc import Generator
from pathlib import Path

import httpx
import pytest

from foodable_api import serve
from tests.core.conftest import (  # noqa: F401 - the server's database fixtures
    migrated_core_template,  # pyright: ignore[reportUnusedImport]
    real_db_name,  # pyright: ignore[reportUnusedImport]
)
from tests.support.app import SECRET, make_settings
from tests.support.pg import TempPostgres, free_port

API_DIR = Path(__file__).parent.parent


@pytest.fixture
def dual_stack(monkeypatch: pytest.MonkeyPatch) -> None:
    """A host with dual-stack sockets, whatever this machine has."""
    monkeypatch.setattr(socket, "has_ipv6", True)
    monkeypatch.setattr(socket, "has_dualstack_ipv6", lambda: True)


@pytest.mark.usefixtures("dual_stack")
def test_the_default_port_is_8080_on_every_address() -> None:
    assert serve.bind_address(make_settings()) == ("::", 8080)


@pytest.mark.usefixtures("dual_stack")
def test_the_port_comes_from_the_environment() -> None:
    assert serve.bind_address(make_settings(PORT="9123")) == ("::", 9123)


def test_a_host_without_dual_stack_sockets_falls_back_to_ipv4(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(socket, "has_dualstack_ipv6", lambda: False)
    assert serve.bind_address(make_settings(PORT="9123")) == ("0.0.0.0", 9123)


def _nodelay(sock: socket.socket) -> bool:
    return sock.getsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY) != 0


@pytest.mark.parametrize("host", ["0.0.0.0", "::"])
def test_every_accepted_connection_sends_without_waiting_on_nagle(host: str) -> None:
    """asyncio sets TCP_NODELAY only on a socket made with IPPROTO_TCP, which
    ``create_server`` does not use, so the listener carries it and Linux hands it
    to each accepted socket. Without it a keep-alive answer written in two parts
    waits ~40 ms on the client's delayed ACK (F149)."""
    if host == "::" and not socket.has_dualstack_ipv6():
        pytest.skip("no dual-stack sockets")
    listener = serve.open_socket(host, 0)
    try:
        assert _nodelay(listener)
        port = listener.getsockname()[1]
        with socket.create_connection(("127.0.0.1", port), timeout=5):
            accepted, _ = listener.accept()
            with accepted:
                assert _nodelay(accepted)
    finally:
        listener.close()


@pytest.fixture
def server(
    pg: TempPostgres,
    real_db_name: str,  # noqa: F811 - the fixture imported above
) -> Generator[tuple[subprocess.Popen[str], int]]:
    """The server on a throwaway migrated database: ``/mcp``'s auth gate reads it."""
    port = free_port()
    env = {
        "PATH": os.environ["PATH"],
        "DATABASE_URL": pg.url_for("postgres", real_db_name),
        "SESSION_SECRET": SECRET,
        "APP_ENV": "test",
        "PORT": str(port),
    }
    process = subprocess.Popen(
        [sys.executable, "-m", "foodable_api.serve"],
        cwd=API_DIR,
        env=env,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        text=True,
    )
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            if process.poll() is not None:
                pytest.fail(f"the server exited early: {process.stdout.read()}")  # type: ignore[union-attr]
            try:
                if httpx.get(f"http://127.0.0.1:{port}/healthz").status_code == 200:
                    break
            except httpx.TransportError:
                time.sleep(0.1)
        else:
            pytest.fail("the server did not come up in 20 s")
        yield process, port
    finally:
        if process.poll() is None:
            process.send_signal(signal.SIGTERM)
            try:
                process.wait(timeout=15)
            except subprocess.TimeoutExpired:
                process.kill()
        if process.stdout:
            process.stdout.close()


@pytest.mark.skipif(not socket.has_dualstack_ipv6(), reason="no dual-stack sockets")
def test_the_server_answers_on_the_port_over_ipv4_and_ipv6(
    server: tuple[subprocess.Popen[str], int],
) -> None:
    _, port = server
    assert httpx.get(f"http://127.0.0.1:{port}/healthz").text == "ok"
    assert httpx.get(f"http://[::1]:{port}/healthz").text == "ok"


def test_post_mcp_answers_over_a_real_socket_with_no_redirect(
    server: tuple[subprocess.Popen[str], int],
) -> None:
    """With no token, the auth gate's 401 and its resource metadata link."""
    _, port = server
    res = httpx.post(
        f"http://127.0.0.1:{port}/mcp",
        headers={"accept": "application/json, text/event-stream"},
        json={
            "jsonrpc": "2.0",
            "id": 1,
            "method": "initialize",
            "params": {
                "protocolVersion": "2025-11-25",
                "capabilities": {},
                "clientInfo": {"name": "pytest", "version": "0"},
            },
        },
    )
    assert res.status_code == 401
    assert res.json()["error"] == "unauthorized"
    assert res.headers["www-authenticate"].startswith("Bearer resource_metadata=")
    assert "location" not in res.headers


def test_sigterm_stops_the_server_after_a_clean_shutdown(
    server: tuple[subprocess.Popen[str], int],
) -> None:
    process, _ = server
    process.send_signal(signal.SIGTERM)
    # uvicorn finishes its shutdown, then re-raises the signal: exit by SIGTERM.
    assert process.wait(timeout=15) in (0, -signal.SIGTERM)
    assert process.stdout is not None
    output = process.stdout.read()
    assert "Traceback" not in output
    assert "Finished server process" in output


def test_a_bad_environment_stops_the_boot_naming_the_variable_only() -> None:
    env = {"PATH": os.environ["PATH"], "DATABASE_URL": "", "SESSION_SECRET": SECRET}
    run = subprocess.run(
        [sys.executable, "-m", "foodable_api.serve"],
        cwd=API_DIR,
        env=env,
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert run.returncode == 1
    assert "DATABASE_URL" in run.stderr + run.stdout
    assert "Traceback" not in run.stderr + run.stdout
