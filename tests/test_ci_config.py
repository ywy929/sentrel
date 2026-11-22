"""The CI workflow keeps its rules as jobs are added: bounded, pinned, cancelling, strict."""

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

from tests.tooling import skip_unless_tool

ROOT = Path(__file__).resolve().parent.parent
WORKFLOW = ROOT / ".github" / "workflows" / "ci.yml"
REQUIRED_JOBS = {"python", "e2e", "ui", "image", "audit", "leak", "demo-smoke"}
PINNED = re.compile(r"^[\w.-]+/[\w./-]+@[0-9a-f]{40}(\s|$)")


@pytest.fixture(scope="module")
def workflow() -> dict[str, Any]:
    loaded = yaml.safe_load(WORKFLOW.read_text())
    assert isinstance(loaded, dict)
    return loaded


def _steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    return list(job.get("steps", []))


def test_required_jobs_exist(workflow: dict[str, Any]) -> None:
    assert REQUIRED_JOBS <= set(workflow["jobs"])


def test_every_job_is_bounded(workflow: dict[str, Any]) -> None:
    for name, job in workflow["jobs"].items():
        assert isinstance(job.get("timeout-minutes"), int), name


def test_superseded_runs_are_cancelled(workflow: dict[str, Any]) -> None:
    concurrency = workflow["concurrency"]
    # Cancel superseded runs on branches, never a run on main.
    assert concurrency["cancel-in-progress"] == "${{ github.ref != 'refs/heads/main' }}"
    assert "github.ref" in concurrency["group"]


def test_least_privilege_token(workflow: dict[str, Any]) -> None:
    assert workflow["permissions"] == {"contents": "read"}


def test_every_action_is_pinned_to_a_sha(workflow: dict[str, Any]) -> None:
    uses = [
        (name, str(step["uses"]))
        for name, job in workflow["jobs"].items()
        for step in _steps(job)
        if "uses" in step
    ]
    assert uses
    for name, ref in uses:
        assert PINNED.match(ref), f"{name}: {ref} is not pinned to a 40-hex SHA"
    for line in WORKFLOW.read_text().splitlines():
        if "uses:" in line:
            assert "#" in line, f"version comment missing: {line.strip()}"


def _pytests(job: dict[str, Any]) -> list[str]:
    return [str(s["run"]) for s in _steps(job) if "pytest" in str(s.get("run", ""))]


def test_the_two_test_passes_run_strictly_in_their_own_jobs(workflow: dict[str, Any]) -> None:
    jobs = workflow["jobs"]
    # The not-e2e pass alone takes about 13 minutes on a fast desktop; GitHub's runners are slower.
    [python] = _pytests(jobs["python"])
    assert '-m "not e2e"' in python and "-W error" in python
    [e2e] = _pytests(jobs["e2e"])
    assert "-m e2e" in e2e and "-W error" in e2e
    for name in ("python", "e2e"):
        assert jobs[name]["timeout-minutes"] == 45, name
    lint = " ".join(str(s.get("run", "")) for s in _steps(jobs["python"]))
    assert "ruff check" in lint and "mypy src" in lint


def test_ui_job_checks_the_ui(workflow: dict[str, Any]) -> None:
    runs = " ".join(str(s["run"]) for s in _steps(workflow["jobs"]["ui"]) if "run" in s)
    assert "npm --prefix ui ci" in runs and "npm --prefix ui run check" in runs


def test_checkouts_do_not_persist_credentials(workflow: dict[str, Any]) -> None:
    for name, job in workflow["jobs"].items():
        for step in _steps(job):
            if str(step.get("uses", "")).startswith("actions/checkout@"):
                assert step["with"]["persist-credentials"] is False, name


def test_audit_job_fails_on_runtime_advisories_only(workflow: dict[str, Any]) -> None:
    steps = _steps(workflow["jobs"]["audit"])
    blocking = " ".join(
        str(s["run"]) for s in steps if "run" in s and not s.get("continue-on-error")
    )
    assert re.search(r"pip-audit@\d+\.\d+\.\d+", blocking), "pip-audit must be pinned"
    assert "npm --prefix ui ci" not in blocking and "--no-dev" in blocking
    assert "--omit=dev --audit-level=high" in blocking
    advisory = [s for s in steps if s.get("continue-on-error") is True]
    assert advisory and all("npm" in str(s["run"]) for s in advisory)


def test_dependabot_covers_every_ecosystem() -> None:
    config = yaml.safe_load((ROOT / ".github" / "dependabot.yml").read_text())
    updates = {u["package-ecosystem"]: u for u in config["updates"]}
    assert set(updates) == {"uv", "npm", "docker", "docker-compose", "github-actions"}
    assert updates["npm"]["directory"] == "/ui"
    for update in updates.values():
        assert update["schedule"]["interval"] == "weekly"


def test_leak_secret_is_step_level_env_only(workflow: dict[str, Any]) -> None:
    job = workflow["jobs"]["leak"]
    assert "SENTREL_LEAK_WORDS" not in str(job.get("env", {}))
    holders = [s for s in _steps(job) if "SENTREL_LEAK_WORDS" in str(s.get("env", {}))]
    assert [s.get("name") for s in holders] == ["Leak check"]


def test_image_job_builds_without_pushing_and_boots(workflow: dict[str, Any]) -> None:
    steps = _steps(workflow["jobs"]["image"])
    build = next(s for s in steps if str(s.get("uses", "")).startswith("docker/build-push-action@"))
    assert build["with"]["push"] is False and build["with"]["load"] is True
    assert build["with"]["cache-from"] == "type=gha"
    assert any("/healthz" in str(s.get("run", "")) for s in steps)


def test_demo_smoke_starts_the_demo_and_waits_for_live_data(workflow: dict[str, Any]) -> None:
    job = workflow["jobs"]["demo-smoke"]
    assert job["timeout-minutes"] <= 20
    steps = _steps(job)
    runs = " ".join(str(s.get("run", "")) for s in steps)
    assert "docker compose --profile demo up -d --build" in runs
    assert "/healthz" in runs and "/api/v1/auth/login" in runs and "/status" in runs
    assert "reporting" in runs
    logs = [
        s for s in steps if "docker compose" in str(s.get("run", "")) and "logs" in str(s["run"])
    ]
    assert logs and all(s.get("if") == "failure()" for s in logs)
    down = [s for s in steps if "down -v" in str(s.get("run", ""))]
    assert down and all(s.get("if") == "always()" for s in down)
    wait = next(s for s in steps if s.get("name") == "Wait for live data")
    assert wait["shell"] == "bash" and "set -euo pipefail" in wait["run"]
    # An empty or null token or site id fails at once, with a message saying which.
    assert "sign-in failed" in wait["run"] and "no site" in wait["run"]


def test_tool_skips_are_off_in_ci_and_on_elsewhere(monkeypatch: pytest.MonkeyPatch) -> None:
    def skips(available: bool) -> bool:
        return bool(skip_unless_tool(available, "x").mark.args[0])

    monkeypatch.delenv("CI", raising=False)
    assert skips(False) and not skips(True)
    monkeypatch.setenv("CI", "true")
    assert not skips(False) and not skips(True)


def test_the_test_jobs_run_with_ci_set(workflow: dict[str, Any]) -> None:
    # GitHub sets CI=true; the tool-dependent tests rely on it to fail rather than skip, so no
    # level of the workflow may override or blank it.
    def envs(node: Any) -> list[dict[str, Any]]:
        found: list[dict[str, Any]] = []
        if isinstance(node, dict):
            if isinstance(node.get("env"), dict):
                found.append(node["env"])
            for value in node.values():
                found += envs(value)
        elif isinstance(node, list):
            for value in node:
                found += envs(value)
        return found

    assert not [env for env in envs(workflow) if "CI" in env]
    assert not [
        step
        for name in ("python", "e2e")
        for step in _steps(workflow["jobs"][name])
        if "CI=" in str(step.get("run", ""))
    ]
