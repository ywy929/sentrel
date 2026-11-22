"""scripts/leak_check.py: forbidden words and secret shapes in files, commits and bundles."""

import importlib.util
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "leak_check.py"
HOOKS = Path(__file__).resolve().parent.parent / "scripts" / "install-hooks.sh"
SAFE_ENV = {"GIT_TERMINAL_PROMPT": "0", "GIT_PAGER": "cat"}
TIMEOUT = 30
GIT_ENV = {
    "GIT_AUTHOR_NAME": "t",
    "GIT_AUTHOR_EMAIL": "t@example.com",
    "GIT_COMMITTER_NAME": "t",
    "GIT_COMMITTER_EMAIL": "t@example.com",
}


def git(repo: Path, *args: str) -> str:
    result = subprocess.run(
        ["git", "-c", "commit.gpgsign=false", *args],
        cwd=repo,
        check=True,
        capture_output=True,
        text=True,
        env={**os.environ, **GIT_ENV, **SAFE_ENV},
        timeout=TIMEOUT,
    )
    return result.stdout.strip()


def run(
    repo: Path, *args: str, words: Path | None = None, env: dict[str, str] | None = None
) -> subprocess.CompletedProcess[str]:
    cmd = [sys.executable, str(SCRIPT), *args]
    if words is not None:
        cmd += ["--words", str(words)]
    full_env = {**os.environ, **SAFE_ENV, **(env or {})}
    return subprocess.run(
        cmd, cwd=repo, capture_output=True, text=True, env=full_env, timeout=TIMEOUT
    )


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


def test_zero_base_scans_every_commit_not_on_a_remote(repo: Path, words: Path) -> None:
    (repo / "a.txt").write_text("one\n")
    commit(repo, "mentions quuxly here")
    for n in range(60):
        (repo / "a.txt").write_text(f"{n}\n")
        commit(repo, f"c{n}")
    zero = f"{'0' * 40}..HEAD"
    assert run(repo, "--range", zero, words=words).returncode == 1
    assert run(repo, "--range", zero, "--ci", words=words).returncode == 1
    assert run(repo, "--range", "..HEAD", "--ci", words=words).returncode == 1


def test_range_scans_lines_added_then_removed(repo: Path, words: Path) -> None:
    (repo / "a.txt").write_text("one\n")
    base = commit(repo, "base")
    (repo / "a.txt").write_text("one\nnow a zorblat\n")
    added = commit(repo, "add a line")
    (repo / "a.txt").write_text("one\n")
    commit(repo, "take it out")
    assert run(repo, words=words).returncode == 0  # the tip is clean
    result = run(repo, "--range", f"{base}..HEAD", words=words)
    assert result.returncode == 1
    assert f"commit {added[:7]} a.txt:2: matched z…(7)" in result.stdout
    assert "zorblat" not in (result.stdout + result.stderr).lower()
    # The whole-history fallback (a new branch in CI) reads the same lines.
    assert run(repo, "--range", f"{'0' * 40}..HEAD", "--ci", words=words).returncode == 1


def test_range_scans_the_pushed_ref_not_the_working_tree(repo: Path, words: Path) -> None:
    (repo / "a.txt").write_text("one\n")
    base = commit(repo, "base")
    git(repo, "checkout", "-q", "-b", "other")
    (repo / "b.txt").write_text("quuxly\n")
    commit(repo, "on another branch")
    git(repo, "checkout", "-q", "main")
    # main's checkout is clean; the ref being pushed is not.
    assert run(repo, "--range", f"{base}..other", words=words).returncode == 1
    # An uncommitted edit is not part of a push.
    (repo / "a.txt").write_text("zorblat\n")
    assert run(repo, "--range", f"{base}..{base}", words=words).returncode == 0


def test_commits_on_a_remote_are_not_rescanned_locally(repo: Path, words: Path) -> None:
    (repo / "a.txt").write_text("one\n")
    sha = commit(repo, "mentions quuxly here")
    git(repo, "update-ref", "refs/remotes/origin/main", sha)
    assert run(repo, "--range", f"{'0' * 40}..HEAD", words=words).returncode == 0


def test_author_and_committer_identity_are_scanned(repo: Path, words: Path) -> None:
    (repo / "a.txt").write_text("one\n")
    git(repo, "add", "-A")
    subprocess.run(
        ["git", "-c", "commit.gpgsign=false", "commit", "-q", "-m", "x"],
        cwd=repo,
        check=True,
        timeout=TIMEOUT,
        env={**os.environ, **GIT_ENV, **SAFE_ENV, "GIT_AUTHOR_NAME": "Zorblat Smith"},
    )
    result = run(repo, "--range", f"{'0' * 40}..HEAD", words=words)
    assert result.returncode == 1
    assert "commit" in result.stdout
    assert "zorblat" not in result.stdout.lower()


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


def test_allow_list_never_applies_to_words(repo: Path, words: Path) -> None:
    (repo / "scripts").mkdir()
    (repo / "scripts" / "leak_allow.txt").write_text("zorblat\n")
    (repo / "a.txt").write_text("zorblat\n")
    commit(repo)
    assert run(repo, words=words).returncode == 1


@pytest.mark.parametrize(
    "text",
    [
        "zorblat_client",
        "ZORBLAT_TOKEN",
        "zorblat2",
        "(zorblat)",
        "zorblat",
    ],
)
def test_letter_only_boundaries_match_identifiers(repo: Path, words: Path, text: str) -> None:
    (repo / "a.txt").write_text(f"x {text} y\n")
    commit(repo)
    assert run(repo, words=words).returncode == 1


@pytest.mark.parametrize("text", ["azorblat", "zorblatx", "Zorblatting"])
def test_adjacent_letters_do_not_match(repo: Path, words: Path, text: str) -> None:
    (repo / "a.txt").write_text(f"{text}\n")
    commit(repo)
    assert run(repo, words=words).returncode == 0


@pytest.mark.parametrize(
    "text",
    ["foo bar", "Foo  Bar", "foo\tbar", "foo-bar", "foo_bar", "foo\nbar", "FOO_BAR"],
)
def test_multi_word_terms_match_variants_with_offset_line(
    repo: Path, tmp_path: Path, text: str
) -> None:
    multi = tmp_path / "multi.txt"
    multi.write_text("foo bar\n")
    (repo / "a.txt").write_text(f"first\n{text}\n")
    commit(repo)
    result = run(repo, words=multi)
    assert result.returncode == 1
    assert "a.txt:2: matched f…(" in result.stdout.lower()


@pytest.mark.parametrize("line", ["re:(unclosed", "re:", "re:x*", "re:\\b", "re:(?=x)"])
def test_bad_regex_line_exits_2_without_the_pattern(repo: Path, tmp_path: Path, line: str) -> None:
    (repo / "a.txt").write_text("clean x\n")
    commit(repo)
    bad = tmp_path / "bad.txt"
    bad.write_text(f"# c\n{line}\n")
    result = run(repo, words=bad)
    assert result.returncode == 2
    assert "invalid pattern on line 2 of the word list" in result.stderr
    assert "unclosed" not in result.stderr


def test_shapes_run_without_a_word_list(repo: Path, tmp_path: Path) -> None:
    (repo / "k.txt").write_text("robot@proj" + ".iam.gserviceaccount.com\n")
    commit(repo)
    missing = tmp_path / "nope.txt"
    local = run(repo, words=missing)
    assert local.returncode == 2
    assert "k.txt:1: matched" in local.stdout
    ci = run(repo, "--ci", words=missing)
    assert ci.returncode == 1
    assert "::warning::" in ci.stdout
    assert "k.txt:1: matched" in ci.stdout


def test_not_a_git_repo_exits_2(tmp_path: Path, words: Path) -> None:
    plain = tmp_path / "plain"
    plain.mkdir()
    result = run(plain, words=words, env={"GIT_CEILING_DIRECTORIES": str(tmp_path)})
    assert result.returncode == 2


def test_unknown_base_fails_closed_locally(repo: Path, words: Path) -> None:
    (repo / "a.txt").write_text("one\n")
    commit(repo)
    result = run(repo, "--range", f"{'1' * 40}..HEAD", words=words)
    assert result.returncode == 2
    assert "zorblat" not in result.stderr.lower()
    # Someone else pushed: say what to do, not git's own error.
    assert "git fetch" in result.stderr
    assert "rev-list" not in result.stderr


def test_missing_bundle_exits_2(repo: Path, words: Path, tmp_path: Path) -> None:
    (repo / "a.txt").write_text("clean\n")
    commit(repo)
    result = run(repo, "--bundle", str(tmp_path / "nope"), words=words)
    assert result.returncode == 2


def test_nul_after_probe_window_does_not_hide_a_hit(repo: Path, words: Path) -> None:
    (repo / "a.txt").write_bytes(b"zorblat\n" + b"x" * 9000 + b"\0")
    commit(repo)
    assert run(repo, words=words).returncode == 1


def test_large_file_is_skipped_with_a_warning(repo: Path, words: Path) -> None:
    (repo / "big.txt").write_bytes(b"zorblat\n" + b"x" * 5_000_001)
    commit(repo)
    result = run(repo, words=words)
    assert result.returncode == 0
    assert "skipping big.txt" in result.stderr


def test_history_mode_finds_removed_content(repo: Path, words: Path) -> None:
    (repo / "a.txt").write_text("zorblat\n")
    commit(repo, "one")
    (repo / "a.txt").write_text("clean\n")
    commit(repo, "two")
    assert run(repo, words=words).returncode == 0
    result = run(repo, "--history", words=words)
    assert result.returncode == 1
    assert "blob" in result.stdout
    assert "zorblat" not in result.stdout.lower()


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


@pytest.mark.parametrize("encoding", ["utf-16", "utf-16-le", "utf-16-be", "utf-32", "utf-32-be"])
def test_bom_marked_wide_text_is_scanned(repo: Path, words: Path, encoding: str) -> None:
    # utf-16 and utf-32 write a BOM; the -le/-be/-32-be variants get one added by hand.
    data = "fine\nthis has a Zorblat inside\n".encode(encoding)
    boms = {
        "utf-16-le": b"\xff\xfe",
        "utf-16-be": b"\xfe\xff",
        "utf-32-be": b"\x00\x00\xfe\xff",
    }
    (repo / "wide.txt").write_bytes(boms.get(encoding, b"") + data)
    commit(repo)
    result = run(repo, words=words)
    assert result.returncode == 1
    assert "wide.txt:2: matched Z…(7)" in result.stdout
    assert "orblat" not in result.stdout + result.stderr


def test_bom_less_wide_text_stays_binary(repo: Path, words: Path) -> None:
    (repo / "wide.txt").write_bytes("zorblat\n".encode("utf-16-le"))
    commit(repo)
    assert run(repo, words=words).returncode == 0


def test_wide_text_added_in_a_range_is_scanned(repo: Path, words: Path) -> None:
    (repo / "a.txt").write_text("one\n")
    first = commit(repo)
    (repo / "wide.txt").write_bytes("zorblat\n".encode("utf-16"))
    commit(repo)
    assert run(repo, "--range", f"{first}..HEAD", words=words).returncode == 1


def test_wide_text_added_then_removed_in_a_range_is_scanned(repo: Path, words: Path) -> None:
    # git's diff calls a UTF-16 file binary, so the added-lines scan sees nothing of it.
    (repo / "a.txt").write_text("one\n")
    first = commit(repo)
    (repo / "wide.txt").write_bytes("zorblat\n".encode("utf-16"))
    commit(repo)
    (repo / "wide.txt").unlink()
    commit(repo)
    result = run(repo, "--range", f"{first}..HEAD", words=words)
    assert result.returncode == 1
    assert "wide.txt" in result.stdout and "orblat" not in result.stdout + result.stderr


def test_a_term_in_a_ref_name_never_reaches_the_output(repo: Path, words: Path) -> None:
    (repo / "a.txt").write_text("one\n")
    commit(repo)
    for spec in ("zorblat-gone..HEAD", "HEAD..zorblat-gone"):
        result = run(repo, "--range", spec, words=words)
        assert result.returncode == 2
        assert "orblat" not in (result.stdout + result.stderr).lower()


def _load_module() -> Any:
    spec = importlib.util.spec_from_file_location("leak_check_under_test", SCRIPT)
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize(
    "output", [b"abc missing\n", b"abc blob 10\nshort", b"abc blob", b"", b"abc blob x\nzz\n"]
)
def test_a_cut_short_cat_file_answer_cannot_check(output: bytes) -> None:
    module = _load_module()
    done = subprocess.CompletedProcess([], 0, stdout=output, stderr=b"")
    module.git = lambda *args, **kwargs: done
    with pytest.raises(module.CannotCheck):
        module.read_blobs(["abc"], ["a.txt"])


def test_missing_blob_cannot_check_in_range_mode(repo: Path, words: Path) -> None:
    # A partial clone has the tree but not the blob: that is "cannot check", never "found".
    (repo / "a.txt").write_text("unique-content-for-a-loose-object\n")
    commit(repo)
    blob = git(repo, "rev-parse", "HEAD:a.txt")
    (repo / ".git" / "objects" / blob[:2] / blob[2:]).unlink()
    result = run(repo, "--range", "HEAD..HEAD", words=words)
    assert result.returncode == 2
    assert "Traceback" not in result.stderr
    assert "leak check:" in result.stderr


def test_clean_repo_passes(repo: Path, words: Path) -> None:
    (repo / "a.txt").write_text("nothing to see\n")
    commit(repo)
    result = run(repo, words=words)
    assert result.returncode == 0
    assert "leak check: ok" in result.stdout


def install(repo: Path, *extra: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["sh", str(HOOKS), *extra],
        cwd=cwd or repo,
        capture_output=True,
        text=True,
        timeout=TIMEOUT,
        env={**os.environ, **SAFE_ENV},
    )


def test_hook_installer_is_idempotent_and_protects_foreign_hooks(repo: Path) -> None:
    hook = repo / ".git" / "hooks" / "pre-push"
    assert install(repo).returncode == 0
    assert os.access(hook, os.X_OK)
    first = hook.read_text()
    assert "leak_check.py" in first
    assert install(repo).returncode == 0
    assert hook.read_text() == first
    hook.write_text("#!/bin/sh\necho foreign\n")
    refused = install(repo)
    assert refused.returncode != 0
    assert "foreign" in hook.read_text()
    assert install(repo, "--force").returncode == 0
    assert "leak_check.py" in hook.read_text()
    assert "foreign" in (repo / ".git" / "hooks" / "pre-push.bak").read_text()


def test_hook_installer_rejects_unknown_arguments(repo: Path) -> None:
    assert install(repo, "--forcce").returncode == 2
    assert not (repo / ".git" / "hooks" / "pre-push").exists()


def test_hook_installs_from_a_subdirectory(repo: Path) -> None:
    sub = repo / "deep" / "er"
    sub.mkdir(parents=True)
    assert install(repo, cwd=sub).returncode == 0
    assert (repo / ".git" / "hooks" / "pre-push").is_file()


def test_hook_skips_deletions_and_passes_zero_base_through(repo: Path) -> None:
    install(repo)
    hook = (repo / ".git" / "hooks" / "pre-push").read_text()
    assert '[ "$local_sha" = "$zero" ] && continue' in hook
    assert '--range "$remote_sha..$local_sha"' in hook


def test_hook_skips_when_the_script_is_absent(repo: Path) -> None:
    install(repo)
    result = subprocess.run(
        [str(repo / ".git" / "hooks" / "pre-push")],
        cwd=repo,
        input="refs/heads/main abc refs/heads/main def\n",
        capture_output=True,
        text=True,
        timeout=TIMEOUT,
        env={**os.environ, **SAFE_ENV},
    )
    assert result.returncode == 0
    assert "skipping" in result.stderr


def _push(repo: Path, words: Path, refs: str) -> subprocess.CompletedProcess[str]:
    """Run the installed hook as `git push` would, with `refs` on its standard input."""
    return subprocess.run(
        [str(repo / ".git" / "hooks" / "pre-push"), "origin", "https://example.invalid/r.git"],
        cwd=repo,
        input=refs,
        capture_output=True,
        text=True,
        timeout=TIMEOUT,
        env={**os.environ, **SAFE_ENV, "SENTREL_LEAK_WORDS_FILE": str(words)},
    )


@pytest.fixture
def hook_words(tmp_path: Path) -> Path:
    # Not "zorblat": the copied script's own docstring uses that one as its example.
    path = tmp_path / "hook-words.txt"
    path.write_text("glorpish\n")
    return path


@pytest.fixture
def hooked(repo: Path) -> Path:
    (repo / "scripts").mkdir()
    shutil.copy(SCRIPT, repo / "scripts" / "leak_check.py")
    (repo / "a.txt").write_text("one\n")
    commit(repo, "base")
    assert install(repo).returncode == 0
    return repo


def test_hook_scans_a_pushed_branch_that_is_not_checked_out(hooked: Path, hook_words: Path) -> None:
    base = git(hooked, "rev-parse", "HEAD")
    git(hooked, "checkout", "-q", "-b", "other")
    (hooked / "a.txt").write_text("one\nglorpish\n")
    commit(hooked, "add")
    (hooked / "a.txt").write_text("one\n")
    tip = commit(hooked, "remove")
    git(hooked, "checkout", "-q", "main")
    result = _push(hooked, hook_words, f"refs/heads/other {tip} refs/heads/other {base}\n")
    assert result.returncode == 1
    assert "glorpish" not in (result.stdout + result.stderr).lower()
    clean = _push(hooked, hook_words, f"refs/heads/main {base} refs/heads/main {base}\n")
    assert clean.returncode == 0, clean.stderr


def test_hook_says_to_fetch_when_the_remote_tip_is_unknown(hooked: Path, hook_words: Path) -> None:
    tip = git(hooked, "rev-parse", "HEAD")
    result = _push(hooked, hook_words, f"refs/heads/main {tip} refs/heads/main {'1' * 40}\n")
    assert result.returncode == 2
    assert "git fetch" in result.stderr


def test_hook_says_the_bundle_is_scanned_as_last_built(hooked: Path, hook_words: Path) -> None:
    (hooked / "ui" / "dist").mkdir(parents=True)
    (hooked / "ui" / "dist" / "index.html").write_text("<p>fine</p>\n")
    tip = git(hooked, "rev-parse", "HEAD")
    result = _push(hooked, hook_words, f"refs/heads/main {tip} refs/heads/main {'0' * 40}\n")
    assert result.returncode == 0, result.stderr
    assert "ui/dist as last built" in result.stderr
