"""scripts/leak_check.py: forbidden words and secret shapes in files, commits and bundles."""

import os
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "leak_check.py"
HOOKS = Path(__file__).resolve().parent.parent / "scripts" / "install-hooks.sh"
GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
}


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, **GIT_ENV},
    )
    return result.stdout.strip()


def run(
    repo: Path, *args: str, words: Path | None = None, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    cmd = [sys.executable, str(SCRIPT), *args]
    if words is not None:
        cmd += ["--words", str(words)]
    full_env = {**os.environ, **(env or {})}
    return subprocess.run(cmd, cwd=repo, capture_output=True, text=True, env=full_env)


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    root = tmp_path / "repo"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    return root


@pytest.fixture
def words(tmp_path: Path) -> Path:
    path = tmp_path / "words.txt"
    path.write_text("# comment\n\nzorblat\nquuxly\nre:QZ-\\d+\n")
    return path


def commit(repo: Path, message: str = "add files") -> str:
    git(repo, "add", "-A")
    git(repo, "commit", "-q", "-m", message)
    return git(repo, "rev-parse", "HEAD")


def test_word_hit_in_file_fails_and_is_redacted(repo: Path, words: Path) -> None:
    (repo / "notes.txt").write_text("fine\nthis has a Zorblat inside\n")
    commit(repo)
    result = run(repo, words=words)
    assert result.returncode == 1
    assert "notes.txt:2: matched Z…(7)" in result.stdout
    assert "zorblat" not in (result.stdout + result.stderr).lower()


def test_word_boundaries_respected(repo: Path, words: Path) -> None:
    (repo / "notes.txt").write_text("unzorblatted\n")
    commit(repo)
    assert run(repo, words=words).returncode == 0


def test_word_in_commit_message_of_range_fails(repo: Path, words: Path) -> None:
    (repo / "a.txt").write_text("one\n")
    first = commit(repo, "first")
    (repo / "a.txt").write_text("two\n")
    commit(repo, "mentions quuxly here")
    result = run(repo, "--range", f"{first}..HEAD", words=words)
    assert result.returncode == 1
    assert "quuxly" not in result.stdout.lower()
    assert "matched q…(6)" in result.stdout
    # Outside the range the message is not scanned.
    assert run(repo, "--range", "HEAD..HEAD", words=words).returncode == 0


def test_new_branch_range_falls_back_to_recent_commits(repo: Path, words: Path) -> None:
    (repo / "a.txt").write_text("one\n")
    commit(repo, "mentions quuxly here")
    result = run(repo, "--range", f"{'0' * 40}..HEAD", words=words)
    assert result.returncode == 1


def test_bundle_hit_fails(repo: Path, words: Path, tmp_path: Path) -> None:
    (repo / "a.txt").write_text("clean\n")
    commit(repo)
    bundle = tmp_path / "dist"
    (bundle / "assets").mkdir(parents=True)
    (bundle / "assets" / "app.js").write_text("var x='zorblat';")
    result = run(repo, "--bundle", str(bundle), words=words)
    assert result.returncode == 1
    assert "app.js:1: matched z…(7)" in result.stdout


def test_regex_term_matches_ticket_pattern(repo: Path, words: Path) -> None:
    (repo / "a.txt").write_text("see QZ-1234 for details\n")
    commit(repo)
    result = run(repo, words=words)
    assert result.returncode == 1
    assert "a.txt:1: matched Q…(7)" in result.stdout


def test_shape_private_key_and_service_account_fail(repo: Path, words: Path) -> None:
    header = "-----BEGIN " + "RSA PRIVATE KEY-----"
    account = "robot@proj" + ".iam.gserviceaccount.com"
    run_url = "https://svc-abc" + ".run.app"
    aws = "AKIA" + "ABCDEFGHIJKLMNOP"
    gh = "ghp_" + "a" * 36
    tunnel = "eyJhIjoi" + "A" * 40
    for name, text in {
        "k.pem": header,
        "sa.txt": account,
        "r.txt": run_url,
        "aws.txt": aws,
        "gh.txt": gh,
        "t.txt": tunnel,
    }.items():
        (repo / name).write_text(text + "\n")
    commit(repo)
    result = run(repo, words=words)
    assert result.returncode == 1
    for name in ("k.pem", "sa.txt", "r.txt", "aws.txt", "gh.txt", "t.txt"):
        assert f"{name}:1: matched" in result.stdout
    assert header not in result.stdout


def test_allow_list_placeholder_passes(repo: Path, words: Path) -> None:
    placeholder = "robot@example" + ".iam.gserviceaccount.com"
    (repo / "scripts").mkdir()
    (repo / "scripts" / "leak_allow.txt").write_text(f"# placeholders\n{placeholder}\n")
    (repo / "doc.md").write_text(f"use {placeholder} here\n")
    commit(repo)
    assert run(repo, words=words).returncode == 0
    (repo / "doc.md").write_text(f"use x{placeholder} here\n")
    git(repo, "add", "-A")
    assert run(repo, words=words).returncode == 1


def test_missing_list_exits_2_locally_and_warns_in_ci(repo: Path, tmp_path: Path) -> None:
    (repo / "a.txt").write_text("clean\n")
    commit(repo)
    missing = tmp_path / "nope.txt"
    local = run(repo, words=missing)
    assert local.returncode == 2
    assert "no word list at" in local.stderr
    assert "SENTREL_LEAK_WORDS_FILE" in local.stderr
    ci = run(repo, "--ci", words=missing)
    assert ci.returncode == 0
    assert "::warning::" in ci.stdout


def test_empty_list_counts_as_missing(repo: Path, tmp_path: Path) -> None:
    (repo / "a.txt").write_text("clean\n")
    commit(repo)
    empty = tmp_path / "empty.txt"
    empty.write_text("")
    assert run(repo, words=empty).returncode == 2
    assert run(repo, "--ci", words=empty).returncode == 0


def test_list_path_from_environment(repo: Path, words: Path) -> None:
    (repo / "a.txt").write_text("zorblat\n")
    commit(repo)
    result = run(repo, env={"SENTREL_LEAK_WORDS_FILE": str(words)})
    assert result.returncode == 1


def test_binary_file_skipped(repo: Path, words: Path) -> None:
    (repo / "blob.bin").write_bytes(b"\x00zorblat\x00")
    commit(repo)
    assert run(repo, words=words).returncode == 0


def test_clean_repo_passes(repo: Path, words: Path) -> None:
    (repo / "a.txt").write_text("nothing to see\n")
    commit(repo)
    result = run(repo, words=words)
    assert result.returncode == 0
    assert "leak check: ok" in result.stdout


def test_hook_installer_is_idempotent_and_protects_foreign_hooks(repo: Path) -> None:
    def install(*extra: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(["sh", str(HOOKS), *extra], cwd=repo, capture_output=True, text=True)

    hook = repo / ".git" / "hooks" / "pre-push"
    assert install().returncode == 0
    assert os.access(hook, os.X_OK)
    first = hook.read_text()
    assert "leak_check.py" in first
    assert install().returncode == 0
    assert hook.read_text() == first
    hook.write_text("#!/bin/sh\necho foreign\n")
    refused = install()
    assert refused.returncode != 0
    assert "foreign" in hook.read_text()
    assert install("--force").returncode == 0
    assert "leak_check.py" in hook.read_text()
