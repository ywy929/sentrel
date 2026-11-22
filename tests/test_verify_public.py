"""``scripts/verify_public.sh``: the runbook's check of the live ingress, run here against
stand-in edges. A correct edge routes by the committed rules; a broken one sends everything to
the API, whose own 404 (the backstop) would otherwise make the check pass."""

import re
import shutil
import socket
import subprocess
import threading
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

from tests.test_deploy_config import _route
from tests.tooling import skip_unless_tool

ROOT = Path(__file__).resolve().parent.parent
SCRIPT = ROOT / "scripts" / "verify_public.sh"
UI_HOST = "sentrel.example.com"
MQTT_HOST = "mqtt.example.com"

pytestmark = skip_unless_tool(
    shutil.which("bash") is not None and shutil.which("curl") is not None, "needs bash and curl"
)

# What a backend answers: (status, headers, body).
Answer = tuple[int, dict[str, str], bytes]


def _api(path: str) -> Answer:
    """The API as the edge reaches it: every answer carries x-request-id; a 404 is JSON."""
    if path in ("/healthz", "/readyz"):
        return 200, {"x-request-id": "r1", "content-type": "application/json"}, b'{"status":"ok"}'
    body = b'{"error":{"code":"not_found","message":"Not Found","details":null}}'
    return 404, {"x-request-id": "r2", "content-type": "application/json"}, body


def _broker(path: str) -> Answer:
    """EMQX's WebSocket listener: the upgrade on /mqtt, nothing else."""
    if path == "/mqtt":
        return (
            101,
            {"upgrade": "websocket", "sec-websocket-accept": "x3JJHMbDL1EzLkh9GBhXDw=="},
            b"",
        )
    return 404, {}, b""


def _dashboard(path: str) -> Answer:
    return 200, {"content-type": "text/html"}, b"<title>EMQX Dashboard</title>"


def _edge(host: str) -> Callable[[str], Answer]:
    """Cloudflare with the committed ingress: its own 404 is empty and has no request id."""
    services = {"http://api:8000": _api, "http://broker:8083": _broker}

    def answer(path: str) -> Answer:
        service = _route(host, path)
        if service == "http_status:404":
            return 404, {}, b""
        return services[service](path)

    return answer


def _normalised(raw: str) -> str:
    """The edge resolves dot segments before matching, as Cloudflare does."""
    out: list[str] = []
    for part in raw.split("?")[0].split("/")[1:]:
        if part == "..":
            if out:
                out.pop()
        elif part != ".":
            out.append(part)
    return "/" + "/".join(out)


def _serve(answer: Callable[[str], Answer]) -> tuple[ThreadingHTTPServer, str]:
    class Handler(BaseHTTPRequestHandler):
        def _reply(self) -> None:
            status, headers, body = answer(_normalised(self.path))
            self.send_response(status)
            for key, value in headers.items():
                self.send_header(key, value)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        do_GET = do_POST = _reply

        def log_message(self, *_: object) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server, f"http://127.0.0.1:{server.server_address[1]}"


def _closed_port_url() -> str:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return f"http://127.0.0.1:{probe.getsockname()[1]}"


@pytest.fixture
def edges() -> Iterator[Callable[..., str]]:
    """Starts a UI edge and an MQTT edge; returns the script's output and exit code."""
    servers: list[ThreadingHTTPServer] = []

    def run(ui: Callable[[str], Answer], mqtt: Callable[[str], Answer] | None) -> str:
        """``mqtt`` None: a port with nothing listening."""
        ui_server, ui_url = _serve(ui)
        servers.append(ui_server)
        if mqtt is None:
            mqtt_url = _closed_port_url()
        else:
            mqtt_server, mqtt_url = _serve(mqtt)
            servers.append(mqtt_server)
        out = subprocess.run(
            ["bash", str(SCRIPT), ui_url, mqtt_url],
            capture_output=True,
            text=True,
            timeout=120,
            check=False,
        )
        return f"exit={out.returncode}\n{out.stdout}{out.stderr}"

    yield run
    for server in servers:
        server.shutdown()
        server.server_close()


def test_script_parses() -> None:
    assert subprocess.run(["bash", "-n", str(SCRIPT)], check=False).returncode == 0


def test_script_holds_no_secret_and_reads_no_env_file() -> None:
    text = SCRIPT.read_text("utf-8")
    assert ".env" not in text
    assert "TOKEN" not in text and "SECRET" not in text and "PASSWORD" not in text
    assert not re.search(r"[0-9a-f]{32}", text)


def test_correct_ingress_passes(edges: Callable[..., str]) -> None:
    out = edges(_edge(UI_HOST), _edge(MQTT_HOST))
    assert out.startswith("exit=0"), out
    assert "FAIL" not in out


def test_a_catch_all_to_the_api_fails_even_though_internal_still_404s(
    edges: Callable[..., str],
) -> None:
    # The likeliest dashboard slip: the UI hostname with no path. The app's backstop still
    # answers /internal/* with 404, so only the edge-vs-API check can see it.
    out = edges(_api, _edge(MQTT_HOST))
    assert out.startswith("exit=1"), out
    assert "FAIL" in out and "/internal/broker/authenticate" in out


def test_an_unanchored_rule_fails(edges: Callable[..., str]) -> None:
    loose = re.compile(r"^/(api/|app|mcp|healthz|readyz)")

    def ui(path: str) -> Answer:
        return _api(path) if loose.search(path) else (404, {}, b"")

    out = edges(ui, _edge(MQTT_HOST))
    assert out.startswith("exit=1"), out
    assert "/apple" in out


def test_a_published_dashboard_fails(edges: Callable[..., str]) -> None:
    out = edges(_edge(UI_HOST), _dashboard)
    assert out.startswith("exit=1"), out
    assert "dashboard" in out.lower()


def test_the_api_answering_on_the_mqtt_host_fails(edges: Callable[..., str]) -> None:
    # A catch-all on the MQTT hostname hands it to the API: 404 and no dashboard, yet misrouted.
    out = edges(_edge(UI_HOST), _api)
    assert out.startswith("exit=1"), out
    assert "mqtt host" in out and "FAIL" in out


def test_an_unrouted_mqtt_host_gets_the_edge_404_and_fails(edges: Callable[..., str]) -> None:
    # No ingress rule for the hostname: Cloudflare's catch-all 404 has no request id and no
    # dashboard, so only the missing upgrade shows it.
    out = edges(_edge(UI_HOST), lambda path: (404, {}, b""))
    assert out.startswith("exit=1"), out
    assert "WebSocket upgrade" in out


def test_an_unreachable_mqtt_host_fails(edges: Callable[..., str]) -> None:
    out = edges(_edge(UI_HOST), None)
    assert out.startswith("exit=1"), out
    assert "did not accept a WebSocket upgrade" in out


@pytest.mark.parametrize("args", [["-h", "-h"], ["https://ok.example", "-o"], ["ftp://x", "y"]])
def test_arguments_must_be_http_urls(args: list[str]) -> None:
    out = subprocess.run(
        ["bash", str(SCRIPT), *args], capture_output=True, text=True, timeout=20, check=False
    )
    assert out.returncode == 2
    assert "usage" in out.stderr.lower()
    assert "Usage: curl" not in out.stdout + out.stderr


def test_usage_without_arguments() -> None:
    out = subprocess.run(["bash", str(SCRIPT)], capture_output=True, text=True, check=False)
    assert out.returncode == 2
    assert "usage" in (out.stdout + out.stderr).lower()
