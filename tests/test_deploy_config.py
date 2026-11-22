"""The public deploy: the tunnel's ingress rules, the ``compose.public.yaml`` overlay rendered
against a dummy ``.env.public``, the committed example of that file, and the settings a public
process refuses to start with."""

import json
import os
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml
from pydantic import ValidationError

from sentrel.settings import (
    DEV_BLOB_SIGNING_SECRET,
    DEV_BROKER_AUTH_SECRET,
    DEV_CHILLNET_VENDOR_SECRET,
    DEV_COMMANDER_SECRET,
    DEV_FORWARDER_SECRET,
    DEV_JWT_SECRET,
    DEV_POLARBASE_VENDOR_SECRET,
    DEV_SCHEDULER_SECRET,
    DEV_SEED_PASSWORD,
    Settings,
)

ROOT = Path(__file__).resolve().parent.parent
OVERLAY = ROOT / "compose.public.yaml"
INGRESS = ROOT / "deploy" / "cloudflared" / "ingress.yml"
EXAMPLE = ROOT / ".env.public.example"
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
UI_HOST = "zorbic.example.net"
# The only hosts a public deploy's vendor integrations may call: the two fake vendor clouds.
VENDOR_HOSTS = ["fakevendor-polarbase", "fakevendor-chillnet"]
MQTT_HOST = "mqtt.zorbic.example.net"

# A complete, made-up .env.public: every value the overlay requires.
DUMMY = {
    "SENTREL_JWT_SECRET": "j" * 40,
    "SENTREL_FORWARDER_SECRET": "f" * 40,
    "SENTREL_BROKER_AUTH_SECRET": "b" * 40,
    "SENTREL_SCHEDULER_SECRET": "s" * 40,
    "SENTREL_COMMANDER_SECRET": "c" * 40,
    "SENTREL_BLOB_SIGNING_SECRET": "l" * 40,
    "SENTREL_SEED_PASSWORD": "quibble-seed-password",
    "SENTREL_SEED_VIEWER_PASSWORD": "quibble-viewer-password",
    "SENTREL_VENDOR_SECRET_POLARBASE_DEMO": "p" * 40,
    "SENTREL_VENDOR_SECRET_CHILLNET_DEMO": "n" * 40,
    "CLOUDFLARE_TUNNEL_TOKEN": "t" * 120,
    "SENTREL_PUBLIC_HOSTNAME": UI_HOST,
}
SECRET_ENV = {
    "SENTREL_JWT_SECRET",
    "SENTREL_FORWARDER_SECRET",
    "SENTREL_BROKER_AUTH_SECRET",
    "SENTREL_SCHEDULER_SECRET",
    "SENTREL_COMMANDER_SECRET",
    "SENTREL_BLOB_SIGNING_SECRET",
}


# --- ingress ----------------------------------------------------------------------------------


def _rules() -> list[dict[str, str]]:
    loaded = yaml.safe_load(INGRESS.read_text("utf-8"))
    rules = loaded["ingress"]
    assert isinstance(rules, list) and rules
    return rules


def _route(host: str, path: str) -> str:
    """The service cloudflared picks: the first rule whose hostname and path (a regex, searched
    as Go's MatchString does) both match; a rule without one matches any."""
    for rule in _rules():
        if "hostname" in rule and rule["hostname"] != host:
            continue
        if "path" in rule and re.search(rule["path"], path) is None:
            continue
        return rule["service"]
    raise AssertionError("no catch-all rule")


def _hosts() -> tuple[str, str]:
    ui, mqtt = (r["hostname"] for r in _rules() if "hostname" in r)
    return ui, mqtt


def test_ingress_ends_with_a_404_catch_all() -> None:
    last = _rules()[-1]
    assert last == {"service": "http_status:404"}


def test_ingress_publishes_only_the_public_paths_of_the_api() -> None:
    ui, _ = _hosts()
    api_rules = [r for r in _rules() if r["service"] == "http://api:8000"]
    assert api_rules == [
        {
            "hostname": ui,
            "path": "^/(api/.*|app(/.*)?|mcp|healthz|readyz)$",
            "service": "http://api:8000",
        }
    ]
    for path in (
        "/api/v1/sites",
        "/api/",
        "/app",
        "/app/",
        "/app/assets/index.js",
        "/mcp",
        "/healthz",
        "/readyz",
    ):
        assert _route(ui, path) == "http://api:8000", path


@pytest.mark.parametrize(
    "path",
    [
        "/internal/broker/authenticate",
        "/internal/broker/push",
        "/internal/scheduler/maintenance",
        "/internal",
        "/blobs/anything",
        "/",
        "/api",
        "/x/api/v1/sites",
        # The regex is anchored: a route that only shares a prefix is not published.
        "/apple",
        "/appadmin",
        "/api-internal",
        "/mcpx",
        "/mcp/x",
        "/healthzz",
        "/readyz/x",
    ],
)
def test_ingress_never_routes_internal_or_unlisted_paths(path: str) -> None:
    ui, _ = _hosts()
    assert _route(ui, path) == "http_status:404"
    assert _route("other.example.net", path) == "http_status:404"


def test_no_rule_path_can_match_internal() -> None:
    for rule in _rules():
        if "path" in rule:
            assert re.search(rule["path"], "/internal/broker/authenticate") is None


def test_mqtt_host_targets_the_websocket_listener() -> None:
    _, mqtt = _hosts()
    assert _route(mqtt, "/mqtt") == "http://broker:8083"
    services = {r["service"] for r in _rules()}
    assert services == {"http://api:8000", "http://broker:8083", "http_status:404"}


# --- the overlay, rendered ----------------------------------------------------------------------


def _compose_available() -> bool:
    if shutil.which("docker") is None:
        return False
    probe = subprocess.run(["docker", "compose", "version"], capture_output=True, check=False)
    return probe.returncode == 0


# In CI these must run: a runner without compose fails them instead of skipping the guard.
needs_compose = pytest.mark.skipif(
    not os.environ.get("CI") and not _compose_available(), reason="docker compose is missing"
)


def _render(
    tmp_path: Path, values: dict[str, str], shell: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    env_file = tmp_path / ".env.public"
    env_file.write_text("".join(f"{k}={v}\n" for k, v in values.items()), "utf-8")
    # Nothing from the shell running the tests: only the dummy file feeds interpolation.
    env = {
        k: v
        for k, v in os.environ.items()
        if not k.startswith(("SENTREL_", "COMPOSE_", "CLOUDFLARE_"))
    } | (shell or {})
    args = ["docker", "compose", "--project-directory", str(ROOT), "--env-file", str(env_file)]
    args += ["-f", str(ROOT / "compose.yaml"), "-f", str(OVERLAY), "--profile", "demo"]
    return subprocess.run(
        [*args, "config", "--format", "json"], capture_output=True, env=env, text=True
    )


@pytest.fixture(scope="module")
def public(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    out = _render(tmp_path_factory.mktemp("public"), DUMMY)
    assert out.returncode == 0, out.stderr
    loaded = json.loads(out.stdout)
    assert isinstance(loaded, dict)
    return loaded


def _required() -> set[str]:
    """Every variable the overlay requires with ``${VAR:?message}``, comments aside."""
    lines = OVERLAY.read_text("utf-8").splitlines()
    code = "\n".join(line for line in lines if not line.lstrip().startswith("#"))
    return set(re.findall(r"\$\{([A-Z0-9_]+):\?", code))


def test_overlay_requires_every_real_value() -> None:
    assert _required() == set(DUMMY)


@needs_compose
@pytest.mark.parametrize("missing", sorted(DUMMY))
def test_overlay_refuses_to_render_without_any_one_value(missing: str, tmp_path: Path) -> None:
    out = _render(tmp_path, {k: v for k, v in DUMMY.items() if k != missing})
    assert out.returncode != 0
    assert missing in out.stderr


@needs_compose
def test_overlay_refuses_an_empty_value(tmp_path: Path) -> None:
    out = _render(tmp_path, DUMMY | {"CLOUDFLARE_TUNNEL_TOKEN": ""})
    assert out.returncode != 0
    assert "CLOUDFLARE_TUNNEL_TOKEN" in out.stderr


@needs_compose
def test_public_deploy_never_shares_the_demos_volumes(public: dict[str, Any]) -> None:
    # A local demo's users keep the demo password: a re-seed leaves existing rows alone.
    assert public["name"] == "sentrel-public"
    assert {v["name"] for v in public["volumes"].values()} >= {
        "sentrel-public_pgdata",
        "sentrel-public_sentrel-var",
    }


@needs_compose
def test_no_service_publishes_a_host_port(public: dict[str, Any]) -> None:
    for name, service in public["services"].items():
        assert not service.get("ports"), name


@needs_compose
def test_every_sentrel_service_runs_public_with_the_real_secrets(public: dict[str, Any]) -> None:
    services = public["services"]
    for name in SENTREL:
        env = services[name]["environment"]
        assert env["SENTREL_ENV"] == "public", name
        for key in SECRET_ENV:
            assert env[key] == DUMMY[key], (name, key)
        assert env["SENTREL_MCP_ALLOWED_ORIGINS"] == f'["https://{UI_HOST}"]', name
        assert json.loads(env["SENTREL_VENDOR_ALLOWED_HOSTS"]) == VENDOR_HOSTS, name
        # Still the compose network inside: never the tunnel.
        assert env["SENTREL_API_URL"] == "http://api:8000", name
        assert env["SENTREL_BROKER_URL"] == "mqtt://broker:1883", name
    for name, service in services.items():
        for key, value in (service.get("environment") or {}).items():
            assert "local-development" not in str(value), (name, key)
            assert value != DEV_SEED_PASSWORD, (name, key)


@needs_compose
def test_public_environments_pass_the_public_settings(
    public: dict[str, Any], monkeypatch: pytest.MonkeyPatch
) -> None:
    for name in SENTREL:
        with monkeypatch.context() as m:
            for key in [k for k in os.environ if k.startswith("SENTREL_")]:
                m.delenv(key)
            for key, value in public["services"][name]["environment"].items():
                m.setenv(key, str(value))
            assert Settings(_env_file=None).env == "public", name


@needs_compose
def test_seed_password_and_vendor_secrets_come_from_the_file(public: dict[str, Any]) -> None:
    services = public["services"]
    assert (
        services["seed"]["environment"]["SENTREL_SEED_PASSWORD"] == DUMMY["SENTREL_SEED_PASSWORD"]
    )
    for ref in ("POLARBASE_DEMO", "CHILLNET_DEMO"):
        key = f"SENTREL_VENDOR_SECRET_{ref}"
        assert services["seed"]["environment"][key] == DUMMY[key]
        assert services["api"]["environment"][key] == DUMMY[key]


@needs_compose
def test_public_overlay_requires_viewer_password(public: dict[str, Any], tmp_path: Path) -> None:
    seed = public["services"]["seed"]["environment"]
    assert seed["SENTREL_SEED_VIEWER_PASSWORD"] == DUMMY["SENTREL_SEED_VIEWER_PASSWORD"]
    # Only the seed holds the seed passwords.
    for name, service in public["services"].items():
        if name != "seed":
            env = service.get("environment") or {}
            assert "SENTREL_SEED_VIEWER_PASSWORD" not in env, name
    values = {k: v for k, v in DUMMY.items() if k != "SENTREL_SEED_VIEWER_PASSWORD"}
    out = _render(tmp_path, values)
    assert out.returncode != 0
    assert "SENTREL_SEED_VIEWER_PASSWORD" in out.stderr


@needs_compose
def test_broker_presents_the_real_auth_secret(public: dict[str, Any]) -> None:
    headers = public["services"]["broker"]["environment"]["EMQX_AUTHENTICATION__1__HEADERS"]
    assert f"Bearer {DUMMY['SENTREL_BROKER_AUTH_SECRET']}" in headers
    url = public["services"]["broker"]["environment"]["EMQX_AUTHENTICATION__1__URL"]
    assert url == "http://api:8000/internal/broker/authenticate"


@needs_compose
def test_a_shell_export_cannot_move_the_broker_auth(tmp_path: Path) -> None:
    """compose.yaml reads SENTREL_BROKER_AUTH_URL (the host lane exports it); the overlay
    pins the in-network API, so a stray export never points EMQX's auth elsewhere."""
    stray = {
        "SENTREL_BROKER_AUTH_URL": "http://host.docker.internal:8000/internal/broker/authenticate"
    }
    out = _render(tmp_path, DUMMY, shell=stray)
    assert out.returncode == 0, out.stderr
    broker = json.loads(out.stdout)["services"]["broker"]["environment"]
    assert broker["EMQX_AUTHENTICATION__1__URL"] == "http://api:8000/internal/broker/authenticate"


@needs_compose
def test_emqx_dashboard_listens_on_loopback_only(public: dict[str, Any]) -> None:
    env = public["services"]["broker"]["environment"]
    assert env["EMQX_DASHBOARD__LISTENERS__HTTP__BIND"] == "127.0.0.1:18083"


@needs_compose
def test_public_services_run_their_own_image_tag(public: dict[str, Any]) -> None:
    # Not the local demo's sentrel:local, so a demo build from another branch is never served.
    for name in SENTREL:
        assert public["services"][name]["image"] == "sentrel:public", name
    builders = {n for n, service in public["services"].items() if "build" in service}
    assert builders == {"migrate"}


@needs_compose
def test_cloudflared_is_pinned_and_runs_the_token_tunnel(public: dict[str, Any]) -> None:
    tunnel = public["services"]["cloudflared"]
    assert re.fullmatch(r"cloudflare/cloudflared:[\d.]+@sha256:[0-9a-f]{64}", tunnel["image"])
    assert tunnel["command"] == ["tunnel", "--no-autoupdate", "run"]
    assert tunnel["environment"]["TUNNEL_TOKEN"] == DUMMY["CLOUDFLARE_TUNNEL_TOKEN"]
    assert tunnel.get("profiles") == ["demo"]
    assert tunnel["depends_on"]["api"]["condition"] == "service_healthy"
    # The token is the tunnel's only secret; nothing else from the deploy reaches it.
    assert not [k for k in tunnel["environment"] if k.startswith("SENTREL_")]


@needs_compose
def test_api_trusts_proxy_headers_only_from_cloudflared(public: dict[str, Any]) -> None:
    import ipaddress

    services = public["services"]
    address = services["cloudflared"]["networks"]["default"]["ipv4_address"]
    assert services["api"]["environment"]["SENTREL_FORWARDED_ALLOW_IPS"] == address
    (pool,) = public["networks"]["default"]["ipam"]["config"]
    subnet = ipaddress.ip_network(pool["subnet"])
    dynamic = ipaddress.ip_network(pool["ip_range"])
    assert ipaddress.ip_address(address) in subnet
    # No other container can be handed the tunnel's address.
    assert ipaddress.ip_address(address) not in dynamic


@needs_compose
def test_long_running_services_survive_a_restart(public: dict[str, Any]) -> None:
    services = public["services"]
    for name in (SENTREL - {"migrate", "seed"}) | {"db", "broker", "cloudflared"}:
        assert services[name]["restart"] == "unless-stopped", name
    for name in ("migrate", "seed"):
        assert services[name]["restart"] == "no", name


def test_overlay_never_hardcodes_the_tunnel_token() -> None:
    text = OVERLAY.read_text("utf-8")
    assert "TUNNEL_TOKEN: ${CLOUDFLARE_TUNNEL_TOKEN:?" in text


# --- the example file ---------------------------------------------------------------------------


def _example() -> dict[str, str]:
    values: dict[str, str] = {}
    for line in EXAMPLE.read_text("utf-8").splitlines():
        if not line.strip() or line.lstrip().startswith("#"):
            continue
        key, sep, value = line.partition("=")
        assert sep, line
        values[key.strip()] = value.strip()
    return values


def test_example_documents_every_required_value() -> None:
    assert set(_example()) >= _required()


def test_example_holds_placeholders_only() -> None:
    for key, value in _example().items():
        assert len(value) <= 12 or re.fullmatch(r"<[^<>]+>", value), key


def test_the_real_file_is_ignored_by_git() -> None:
    out = subprocess.run(["git", "-C", str(ROOT), "check-ignore", "-q", ".env.public"], check=False)
    assert out.returncode == 0


# --- public settings ------------------------------------------------------------------------


def _public(**overrides: object) -> Settings:
    values: dict[str, object] = {
        "env": "public",
        "jwt_secret": "j" * 40,
        "forwarder_secret": "f" * 40,
        "broker_auth_secret": "b" * 40,
        "scheduler_secret": "s" * 40,
        "commander_secret": "c" * 40,
        "blob_signing_secret": "l" * 40,
        "seed_password": "quibble-seed-password",
        "seed_viewer_password": "quibble-viewer-password",
        "mcp_allowed_origins": [f"https://{UI_HOST}"],
        "vendor_allowed_hosts": VENDOR_HOSTS,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)  # type: ignore[arg-type]


def test_public_settings_accept_real_values() -> None:
    settings = _public()
    assert settings.gemini_api_key is None  # the assistant stays optional
    assert settings.blob_store == "local"  # one host: the API serves its own blobs
    # Only the seed needs them.
    assert _public(seed_password=None, seed_viewer_password=None).seed_password is None


@pytest.mark.parametrize(
    ("setting", "default"),
    [
        ("jwt_secret", DEV_JWT_SECRET),
        ("forwarder_secret", DEV_FORWARDER_SECRET),
        ("broker_auth_secret", DEV_BROKER_AUTH_SECRET),
        ("scheduler_secret", DEV_SCHEDULER_SECRET),
        ("commander_secret", DEV_COMMANDER_SECRET),
        ("blob_signing_secret", DEV_BLOB_SIGNING_SECRET),
        ("seed_password", DEV_SEED_PASSWORD),
        ("vendor_secret_polarbase_demo", DEV_POLARBASE_VENDOR_SECRET),
        ("vendor_secret_chillnet_demo", DEV_CHILLNET_VENDOR_SECRET),
    ],
)
def test_public_settings_refuse_a_development_value(setting: str, default: str) -> None:
    with pytest.raises(ValidationError, match=setting):
        _public(**{setting: default})


@pytest.mark.parametrize(
    ("variable", "default"),
    [
        ("SENTREL_VENDOR_SECRET_POLARBASE_DEMO", DEV_POLARBASE_VENDOR_SECRET),
        ("SENTREL_VENDOR_SECRET_CHILLNET_DEMO", DEV_CHILLNET_VENDOR_SECRET),
    ],
)
def test_public_settings_refuse_the_demos_vendor_secrets_from_the_environment(
    variable: str, default: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The variable the API resolves (and the seed writes into the fakes) is the one checked."""
    monkeypatch.setenv(variable, default)
    with pytest.raises(ValidationError, match="vendor_secret"):
        _public()
    monkeypatch.setenv(variable, "q" * 40)
    assert _public().env == "public"
    # Local keeps them: they are compose.yaml's demo defaults.
    monkeypatch.setenv(variable, default)
    assert Settings(_env_file=None).env == "local"


def test_public_settings_refuse_no_mcp_origin() -> None:
    with pytest.raises(ValidationError, match="mcp_allowed_origins"):
        _public(mcp_allowed_origins=[])


def test_public_settings_require_vendor_allow_list() -> None:
    with pytest.raises(ValidationError, match="vendor_allowed_hosts"):
        _public(vendor_allowed_hosts=[])
    assert Settings(_env_file=None).vendor_allowed_hosts == []  # local: no restriction


@pytest.mark.parametrize(
    ("viewer", "needle"),
    [
        ("quibble-seed-password", "differ"),
        ("ninechars", "10 characters"),
        (" " * 12, "10 characters"),
        (None, "required"),
    ],
)
def test_public_settings_refuse_a_weak_or_shared_viewer_password(
    viewer: str | None, needle: str
) -> None:
    with pytest.raises(ValidationError, match=f"seed_viewer_password.*{needle}"):
        _public(seed_viewer_password=viewer)


def test_public_rules_bind_only_the_public_env() -> None:
    local = Settings(_env_file=None, seed_password=DEV_SEED_PASSWORD)
    assert local.mcp_allowed_origins == []
    with pytest.raises(ValidationError, match="blob_store"):
        _public(env="production", mcp_allowed_origins=[])


def test_a_refused_public_start_prints_no_part_of_a_secret(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The error lands in `docker compose logs`: it names the setting, never echoes values."""
    secrets = {
        "SENTREL_JWT_SECRET": "jwtzorbicQ7" * 4,
        "SENTREL_FORWARDER_SECRET": "fwdzorbicQ7" * 4,
        "SENTREL_BROKER_AUTH_SECRET": "brkzorbicQ7" * 4,
        "SENTREL_SCHEDULER_SECRET": "schzorbicQ7" * 4,
        "SENTREL_COMMANDER_SECRET": "cmdzorbicQ7" * 4,
        "SENTREL_BLOB_SIGNING_SECRET": "blbzorbicQ7" * 4,
        "SENTREL_SEED_PASSWORD": "seedzorbicQ7",
        "SENTREL_SEED_VIEWER_PASSWORD": "seedzorbicQ7",  # refused: equal to the admin one
        "SENTREL_VENDOR_SECRET_POLARBASE_DEMO": "polzorbicQ7" * 4,
        "SENTREL_VENDOR_SECRET_CHILLNET_DEMO": "chlzorbicQ7" * 4,
    }
    for key in [k for k in os.environ if k.startswith("SENTREL_")]:
        monkeypatch.delenv(key)
    for key, value in (
        secrets.items()
        | {
            "SENTREL_ENV": "public",
            "SENTREL_MCP_ALLOWED_ORIGINS": f'["https://{UI_HOST}"]',
            "SENTREL_VENDOR_ALLOWED_HOSTS": json.dumps(VENDOR_HOSTS),
        }.items()
    ):
        monkeypatch.setenv(key, value)
    with pytest.raises(ValidationError, match="seed_viewer_password") as caught:
        Settings(_env_file=None)
    text = str(caught.value)
    assert "zorbic" not in text and "Q7" not in text
