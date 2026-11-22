"""The demo profile's compose model: start order, the one image, no source mounts."""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest

from sentrel.settings import DEV_CHILLNET_VENDOR_SECRET, DEV_POLARBASE_VENDOR_SECRET
from tests.conftest import PG_IMAGE
from tests.emqx import EMQX_IMAGE
from tests.tooling import skip_unless_tool

ROOT = Path(__file__).resolve().parent.parent
SENTREL = {
    "migrate",
    "seed",
    "api",
    "forwarder",
    "scheduler",
    "simulator",
    "fakevendor-polarbase",
    "fakevendor-chillnet",
}


def _compose_available() -> bool:
    if shutil.which("docker") is None:
        return False
    probe = subprocess.run(["docker", "compose", "version"], capture_output=True, check=False)
    return probe.returncode == 0


pytestmark = skip_unless_tool(_compose_available(), "docker compose is missing")


def _config(*profile: str, shell: dict[str, str] | None = None) -> dict[str, Any]:
    # A clean environment: no SENTREL_* or COMPOSE_* overrides from the shell running the tests,
    # and no developer's .env (compose reads it for interpolation).
    env = {k: v for k, v in os.environ.items() if not k.startswith(("SENTREL_", "COMPOSE_"))}
    env |= shell or {}
    args = ["docker", "compose", "--project-directory", str(ROOT), "-f", str(ROOT / "compose.yaml")]
    args += ["--env-file", os.devnull]
    for name in profile:
        args += ["--profile", name]
    out = subprocess.run(
        [*args, "config", "--format", "json"], capture_output=True, check=True, env=env, text=True
    )
    loaded = json.loads(out.stdout)
    assert isinstance(loaded, dict)
    return loaded


@pytest.fixture(scope="module")
def demo() -> dict[str, Any]:
    services = _config("demo")["services"]
    assert isinstance(services, dict)
    return services


def _conditions(service: dict[str, Any]) -> dict[str, str]:
    return {name: dep["condition"] for name, dep in service.get("depends_on", {}).items()}


def test_without_the_profile_only_the_infrastructure_starts() -> None:
    # The broker lane runs the API on the host: `docker compose up -d db broker`.
    assert set(_config()["services"]) == {"db", "broker"}


def test_demo_profile_has_every_process(demo: dict[str, Any]) -> None:
    assert set(demo) >= SENTREL | {"db", "broker"}


def test_start_order(demo: dict[str, Any]) -> None:
    assert _conditions(demo["migrate"]) == {"db": "service_healthy"}
    assert _conditions(demo["seed"])["migrate"] == "service_completed_successfully"
    api = _conditions(demo["api"])
    assert api["seed"] == "service_completed_successfully"
    assert api["broker"] == "service_started"  # the broker starts first, as on the host
    for name in ("forwarder", "scheduler", "simulator"):
        assert _conditions(demo[name])["api"] == "service_healthy", name
    for name in ("forwarder", "simulator"):
        assert _conditions(demo[name])["broker"] == "service_healthy", name
    for name in ("fakevendor-polarbase", "fakevendor-chillnet"):
        assert _conditions(demo[name])["seed"] == "service_completed_successfully", name


def test_infrastructure_and_api_have_healthchecks(demo: dict[str, Any]) -> None:
    for name in ("db", "broker", "api"):
        assert demo[name]["healthcheck"]["test"], name
    # The slim image has no curl.
    assert "curl" not in json.dumps(demo["api"]["healthcheck"]["test"])
    assert "/readyz" in json.dumps(demo["api"]["healthcheck"]["test"])


def test_every_sentrel_service_uses_the_built_image(demo: dict[str, Any]) -> None:
    for name in SENTREL:
        service = demo[name]
        assert service["image"] == "sentrel:local", name
        assert service.get("profiles") == ["demo"], name
    # Built once, by the first service to start: one image, not one per service.
    builders = {name for name, service in demo.items() if "build" in service}
    assert builders == {"migrate"}
    assert Path(demo["migrate"]["build"]["context"]) == ROOT


def test_no_service_mounts_the_source_tree(demo: dict[str, Any]) -> None:
    for name, service in demo.items():
        for volume in service.get("volumes", []):
            if volume["type"] != "bind":
                continue
            assert name not in SENTREL, f"{name} has a bind mount"
            source = Path(volume["source"])
            # Only the db init script and the broker's config files, never the code.
            assert source.is_relative_to(ROOT / "docker"), f"{name} mounts {source}"


def test_seed_output_reaches_its_readers_through_the_var_volume(demo: dict[str, Any]) -> None:
    def var(name: str) -> dict[str, Any]:
        return next(v for v in demo[name]["volumes"] if v["source"] == "sentrel-var")

    assert var("seed")["target"] == "/app/var" and not var("seed").get("read_only")
    for name in ("simulator", "fakevendor-polarbase", "fakevendor-chillnet"):
        assert var(name)["target"] == "/app/var" and var(name)["read_only"] is True, name
    assert "sentrel-var" not in json.dumps(demo["api"].get("volumes", []))


def test_demo_environment(demo: dict[str, Any]) -> None:
    for name in SENTREL:
        env = demo[name]["environment"]
        assert env["SENTREL_ENV"] == "local", name
        assert "@db:5432/" in env["SENTREL_DATABASE_URL"], name
        assert env["SENTREL_BROKER_URL"] == "mqtt://broker:1883", name
        assert env["SENTREL_API_URL"] == "http://api:8000", name
    assert "sentrel_owner" in demo["migrate"]["environment"]["SENTREL_MIGRATION_DATABASE_URL"]
    assert demo["seed"]["environment"]["SENTREL_SEED_PASSWORD"] == "demo-password"
    # The broker and the API share one auth secret.
    secret = demo["api"]["environment"]["SENTREL_BROKER_AUTH_SECRET"]
    assert secret in demo["broker"]["environment"]["EMQX_AUTHENTICATION__1__HEADERS"]


def test_broker_authenticates_against_the_api_service(demo: dict[str, Any]) -> None:
    url = demo["broker"]["environment"]["EMQX_AUTHENTICATION__1__URL"]
    assert url == "http://api:8000/internal/broker/authenticate"


def test_api_is_published_and_one_shots_do_not_restart(demo: dict[str, Any]) -> None:
    assert any(p["target"] == 8000 for p in demo["api"]["ports"])
    for name in ("migrate", "seed"):
        assert demo[name].get("restart", "no") == "no", name
    for name in SENTREL - {"migrate", "seed"}:
        assert demo[name].get("restart") == "on-failure", name


def test_seed_output_readers_restart_when_seed_is_restarted(demo: dict[str, Any]) -> None:
    # `depends_on.restart: true` makes compose restart a reader when compose itself restarts or
    # recreates `seed` (each `up` reruns it, rotating the simulator's broker passwords and
    # rewriting the fake vendor configs). It does not restart readers if something else reruns
    # the seed container.
    for name in ("simulator", "fakevendor-polarbase", "fakevendor-chillnet"):
        dep = demo[name]["depends_on"]["seed"]
        assert dep["condition"] == "service_completed_successfully", name
        assert dep["restart"] is True, name


def test_vendor_lane_is_wired_to_the_fake_clouds(demo: dict[str, Any]) -> None:
    command = demo["seed"]["command"]
    template = command[command.index("--fakevendor-base-url-template") + 1]
    assert template == "http://fakevendor-{slug}:{port}"
    for ref in ("POLARBASE_DEMO", "CHILLNET_DEMO"):
        key = f"SENTREL_VENDOR_SECRET_{ref}"
        # The seed writes the fake's config with the secret the API resolves.
        assert demo["seed"]["environment"][key] == demo["api"]["environment"][key], ref
        assert len(demo["api"]["environment"][key]) >= 32, ref


def test_the_assistant_key_reaches_only_the_api(demo: dict[str, Any]) -> None:
    # Unset: an empty value, which leaves the assistant off.
    assert demo["api"]["environment"]["SENTREL_GEMINI_API_KEY"] == ""
    for name in SENTREL - {"api"}:
        assert "SENTREL_GEMINI_API_KEY" not in demo[name]["environment"], name
    keyed = _config("demo", shell={"SENTREL_GEMINI_API_KEY": "zorblat-test-key"})["services"]
    assert keyed["api"]["environment"]["SENTREL_GEMINI_API_KEY"] == "zorblat-test-key"


def test_published_ports_listen_on_loopback_only(demo: dict[str, Any]) -> None:
    # The host may be on a LAN, and the demo runs on published development secrets.
    published = [(name, port) for name, svc in demo.items() for port in svc.get("ports", [])]
    assert {name for name, _ in published} >= {"api", "db", "broker"}
    for name, port in published:
        assert port.get("host_ip") == "127.0.0.1", (name, port)


def test_the_bind_address_widens_every_published_port() -> None:
    services = _config("demo", shell={"SENTREL_BIND_ADDRESS": "0.0.0.0"})["services"]
    for name, service in services.items():
        for port in service.get("ports", []):
            assert port.get("host_ip") == "0.0.0.0", (name, port)


def test_infrastructure_images_are_pinned_by_digest_and_match_the_tests(
    demo: dict[str, Any],
) -> None:
    for name in ("db", "broker"):
        assert re.fullmatch(r"[\w./-]+:[\w.-]+@sha256:[0-9a-f]{64}", demo[name]["image"]), name
    # testcontainers start the same images the demo and the public deploy run.
    assert demo["db"]["image"] == PG_IMAGE
    assert demo["broker"]["image"] == EMQX_IMAGE


def test_demo_vendor_secrets_are_the_ones_public_refuses(demo: dict[str, Any]) -> None:
    env = demo["api"]["environment"]
    assert env["SENTREL_VENDOR_SECRET_POLARBASE_DEMO"] == DEV_POLARBASE_VENDOR_SECRET
    assert env["SENTREL_VENDOR_SECRET_CHILLNET_DEMO"] == DEV_CHILLNET_VENDOR_SECRET
