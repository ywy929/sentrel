"""The container image builds, boots, serves the UI and runs as a non-root user.

Marked e2e: it builds the image (slow) and needs a Docker daemon.
"""

import shutil
import socket
import subprocess
import time
import urllib.error
import urllib.request
import uuid
from collections.abc import Iterator
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent

pytestmark = pytest.mark.e2e


def _docker(*args: str, timeout: float = 120) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["docker", *args], capture_output=True, text=True, timeout=timeout, check=False
    )


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


@pytest.fixture(scope="module")
def image() -> Iterator[str]:
    if shutil.which("docker") is None or _docker("info").returncode != 0:
        pytest.skip("a Docker daemon is not available")
    tag = f"sentrel-test:{uuid.uuid4().hex[:12]}"
    try:
        built = _docker("build", "-t", tag, str(ROOT), timeout=900)
        assert built.returncode == 0, built.stderr[-3000:]
        yield tag
    finally:
        _docker("rmi", "-f", tag)


@pytest.fixture(scope="module")
def container(image: str) -> Iterator[tuple[str, int]]:
    port = _free_port()
    name = f"sentrel-image-test-{uuid.uuid4().hex[:8]}"
    started = _docker(
        "run",
        "-d",
        "--name",
        name,
        "-p",
        f"127.0.0.1:{port}:8000",
        "-e",
        "SENTREL_ENV=local",
        image,
    )
    assert started.returncode == 0, started.stderr
    try:
        yield name, port
    finally:
        _docker("rm", "-f", name)


def _get(port: int, path: str, wait: float = 30) -> int:
    deadline = time.monotonic() + wait
    while True:
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}{path}", timeout=3) as resp:
                return int(resp.status)
        except urllib.error.HTTPError as error:
            return error.code
        except OSError:
            if time.monotonic() > deadline:
                raise
            time.sleep(0.5)


def test_image_boots_and_serves_app(container: tuple[str, int]) -> None:
    name, port = container
    try:
        assert _get(port, "/healthz") == 200
        assert _get(port, "/app/") == 200
    except Exception:
        print(_docker("logs", name).stdout)
        raise


def test_image_runs_as_non_root(container: tuple[str, int]) -> None:
    name, _ = container
    assert _docker("exec", name, "id", "-u").stdout.strip() == "10001"


def test_cli_is_on_path_for_every_other_process(image: str) -> None:
    result = _docker("run", "--rm", image, "sentrel", "--help")
    assert result.returncode == 0, result.stderr
    assert "simulate" in result.stdout


def test_default_write_paths_are_writable_and_migrations_ship(image: str) -> None:
    # var/ is where blobs, the dead-letter file and seed output land by default.
    wrote = _docker("run", "--rm", image, "sh", "-c", "touch /app/var/probe && id -u")
    assert wrote.returncode == 0, wrote.stderr
    heads = _docker("run", "--rm", image, "alembic", "-c", "alembic.ini", "heads")
    assert heads.returncode == 0, heads.stderr
    assert "(head)" in heads.stdout


def test_container_stops_gracefully(image: str) -> None:
    name = f"sentrel-stop-test-{uuid.uuid4().hex[:8]}"
    started = _docker("run", "-d", "--name", name, "-e", "SENTREL_ENV=local", image)
    assert started.returncode == 0, started.stderr
    try:
        logs = ""
        for _ in range(60):
            logs = _docker("logs", name).stderr + _docker("logs", name).stdout
            if "Application startup complete" in logs:
                break
            time.sleep(0.5)
        assert "Application startup complete" in logs
        began = time.monotonic()
        stopped = _docker("stop", "-t", "10", name, timeout=30)
        assert stopped.returncode == 0
        assert time.monotonic() - began < 8, "docker stop fell back to SIGKILL"
        exit_code = _docker("inspect", "--format", "{{.State.ExitCode}}", name).stdout.strip()
        assert exit_code == "0"
    finally:
        _docker("rm", "-f", name)
