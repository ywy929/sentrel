"""Broker URLs, turned into ``aiomqtt.Client`` connection options.

``mqtt://`` and ``mqtts://`` speak MQTT over TCP; ``ws://`` and ``wss://`` over WebSockets,
with the URL path as the WebSocket path (default ``/mqtt``, EMQX's). The ``s`` schemes use TLS
with the system's trust store and hostname checking. A URL carrying ``user:password@`` is
refused: credentials come from each process's settings. Inside compose the processes use plain
``mqtt://broker:1883``; WebSockets are for devices outside the host.
"""

import ssl
from typing import Literal, TypedDict
from urllib.parse import urlsplit

DEFAULT_WEBSOCKET_PATH = "/mqtt"
# scheme -> (transport, default port, TLS)
_SCHEMES: dict[str, tuple[Literal["tcp", "websockets"], int, bool]] = {
    "mqtt": ("tcp", 1883, False),
    "mqtts": ("tcp", 8883, True),
    "ws": ("websockets", 80, False),
    "wss": ("websockets", 443, True),
}


class ClientKwargs(TypedDict):
    hostname: str
    port: int
    transport: Literal["tcp", "websockets"]
    websocket_path: str | None
    tls_context: ssl.SSLContext | None


def client_kwargs(url: str) -> ClientKwargs:
    """The connection options for ``url``; ``ValueError`` for a scheme sentrel cannot speak."""
    parts = urlsplit(url)
    scheme = parts.scheme.lower()
    if scheme not in _SCHEMES:
        # The scheme only: a URL can carry credentials.
        raise ValueError(
            f"The broker URL must start with mqtt://, mqtts://, ws:// or wss://, not {scheme!r}"
        )
    if parts.username is not None or parts.password is not None:
        # Never echoed: the point is that they should not be here at all.
        raise ValueError(
            "The broker URL must not carry credentials (user:password@); each process takes "
            "its broker username and password from its own settings"
        )
    transport, default_port, tls = _SCHEMES[scheme]
    path = None
    if transport == "websockets":
        path = parts.path if parts.path not in ("", "/") else DEFAULT_WEBSOCKET_PATH
    return {
        "hostname": parts.hostname or "localhost",
        "port": parts.port or default_port,
        "transport": transport,
        "websocket_path": path,
        "tls_context": ssl.create_default_context() if tls else None,
    }
