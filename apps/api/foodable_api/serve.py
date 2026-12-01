"""``python -m foodable_api.serve``: the api's process entry (Q60).

Binds ``::`` and ``PORT`` (default 8080), so the same image answers on a host's IPv6
private network (Railway) and on IPv4. Where the host has no dual-stack sockets it binds
``0.0.0.0`` instead. A bare ``uvicorn`` command binds 127.0.0.1:8000 and ignores
``PORT``, which is why the image does not run it.
"""

import logging
import signal
import socket
import sys
from types import FrameType

import uvicorn

from foodable_api.core.config import ConfigError, Settings
from foodable_api.core.http import ShutdownGate
from foodable_api.main import create_app

logger = logging.getLogger("foodable.serve")

GRACEFUL_SHUTDOWN_S = 10


def bind_address(settings: Settings) -> tuple[str, int]:
    host = "::" if socket.has_ipv6 and socket.has_dualstack_ipv6() else "0.0.0.0"  # noqa: S104
    return host, settings.port


def open_socket(host: str, port: int) -> socket.socket:
    """The listening socket. For ``::`` it is dual-stack: it takes IPv4 clients too.

    uvicorn would bind ``::`` through asyncio, which sets IPV6_V6ONLY and so leaves
    IPv4 unanswered; a socket made here is passed to it instead.
    """
    if host == "::":
        return socket.create_server(
            (host, port), family=socket.AF_INET6, dualstack_ipv6=True
        )
    return socket.create_server((host, port))


class DrainingServer(uvicorn.Server):
    """A uvicorn server that closes the gate the moment it is told to stop.

    From then on health checks fail and every request is refused with a 503 and
    ``Retry-After``, so the platform stops routing here while in-flight work finishes.
    """

    def __init__(self, config: uvicorn.Config, gate: ShutdownGate) -> None:
        super().__init__(config)
        self._gate = gate

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        self._gate.begin()
        super().handle_exit(sig, frame)


def main() -> int:
    logging.basicConfig(level=logging.INFO, format="%(message)s", stream=sys.stdout)
    try:
        settings = Settings.from_env()
    except ConfigError as error:
        print(f"[config] {error}", file=sys.stderr)
        return 1
    host, port = bind_address(settings)
    app = create_app(settings)
    config = uvicorn.Config(
        app,
        host=host,
        port=port,
        # Our own access log, and the app resolves the client address itself.
        log_config=None,
        access_log=False,
        proxy_headers=False,
        server_header=False,
        timeout_graceful_shutdown=GRACEFUL_SHUTDOWN_S,
    )
    server = DrainingServer(config, app.state.shutdown)
    sock = open_socket(host, port)
    logger.info("[serve] listening on [%s]:%d", host, port)
    server.run(sockets=[sock])
    return 0


if __name__ == "__main__":
    signal.signal(signal.SIGINT, signal.default_int_handler)
    raise SystemExit(main())
