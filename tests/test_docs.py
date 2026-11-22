"""The public docs hold together: links resolve, decision records keep their shape, the README
stays a front page, and every ``uv run sentrel`` command shown names a real command and options.
"""

import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
import typer

from sentrel.cli import app as cli

ROOT = Path(__file__).resolve().parent.parent
README = ROOT / "README.md"
DOCS = ROOT / "docs"
ADR_DIR = DOCS / "adr"

WALKTHROUGHS = [
    "identity-and-tenancy",
    "catalogue-and-direct-ingest",
    "broker-lane",
    "vendor-lane",
    "alarms",
    "control",
    "blobs-and-events",
    "mcp",
    "assistant-ui-scenarios",
]
ADR_HEADINGS = ["Status", "Context", "Decision", "Alternatives", "Consequences", "Revisit if"]

FENCE = re.compile(r"^(```|~~~)")
INLINE_CODE = re.compile(r"`[^`]*`")
INLINE_LINK = re.compile(r"\[(?:[^\[\]]|\[[^\]]*\])*\]\(\s*<?([^)\s>]+)>?(?:\s+\"[^\"]*\")?\s*\)")
REFERENCE_LINK = re.compile(r"^\s*\[[^\]]+\]:\s*<?(\S+?)>?(?:\s+\"[^\"]*\")?\s*$")
HEADING = re.compile(r"^(#{1,6})\s+(.*?)\s*#*\s*$")
SCHEME = re.compile(r"^[a-z][a-z0-9+.-]*:", re.IGNORECASE)
# `uv run sentrel ...`, optionally after VAR=value prefixes (a value may be a `<placeholder>`).
SENTREL_LINE = re.compile(r"^(?:[A-Z_][A-Z0-9_]*=(?:<[^>]*>|\S*)\s+)*uv run sentrel\b(.*)$")
SHELL_END = re.compile(r"\s(?:#|\||&&|&|;|>)")
# `$(...)` substitutions are skipped on purpose: where the inner command ends is a matter of
# shell quoting this check does not parse, and no doc shows a sentrel command inside one.
SUBSTITUTION = re.compile(r"\$\([^()]*\)")
SEPARATOR = re.compile(r"&&|\|\||;")
PROMPT = re.compile(r"^\$\s+")


def _markdown_files() -> list[Path]:
    return [README, *sorted(DOCS.rglob("*.md"))]


def _prose_lines(text: str) -> Iterator[str]:
    """Lines outside fenced code blocks, with inline code removed."""
    fenced = False
    for line in text.splitlines():
        if FENCE.match(line.strip()):
            fenced = not fenced
            continue
        if not fenced:
            yield INLINE_CODE.sub("", line)


def _code_lines(text: str) -> Iterator[str]:
    """Lines inside fenced code blocks, with backslash continuations joined."""
    fenced = False
    pending = ""
    for line in text.splitlines():
        if FENCE.match(line.strip()):
            fenced = not fenced
            pending = ""
            continue
        if not fenced:
            continue
        if line.rstrip().endswith("\\"):
            pending += line.rstrip()[:-1] + " "
            continue
        yield pending + line
        pending = ""


def _links(text: str) -> list[str]:
    found: list[str] = []
    for line in _prose_lines(text):
        found += INLINE_LINK.findall(line)
        reference = REFERENCE_LINK.match(line)
        if reference:
            found.append(reference.group(1))
    return found


def _slug(heading: str) -> str:
    """GitHub's anchor for a heading: lowercase, punctuation dropped, spaces to hyphens."""
    text = INLINE_CODE.sub(lambda m: m.group(0).strip("`"), heading)
    text = re.sub(r"\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"[^\w\- ]", "", text.lower())
    return text.replace(" ", "-")


def _anchors(path: Path) -> set[str]:
    seen: dict[str, int] = {}
    anchors: set[str] = set()
    fenced = False
    for line in path.read_text().splitlines():
        if FENCE.match(line.strip()):
            fenced = not fenced
            continue
        match = None if fenced else HEADING.match(line)
        if not match:
            continue
        slug = _slug(match.group(2))
        count = seen.get(slug, 0)
        seen[slug] = count + 1
        anchors.add(slug if count == 0 else f"{slug}-{count}")
    return anchors


def _broken_links(path: Path, root: Path = ROOT) -> list[str]:
    broken = []
    for link in _links(path.read_text()):
        if SCHEME.match(link) or link.startswith("//"):
            continue
        target, _, anchor = link.partition("#")
        resolved = path if not target else (path.parent / target).resolve()
        if not resolved.exists():
            broken.append(f"{link} (no such file)")
        elif root.resolve() not in [resolved, *resolved.parents]:
            broken.append(f"{link} (outside the repository)")
        elif anchor and resolved.suffix == ".md" and anchor not in _anchors(resolved):
            broken.append(f"{link} (no heading #{anchor})")
    return broken


def test_the_public_documents_exist() -> None:
    expected = [
        README,
        DOCS / "README.md",
        DOCS / "deploy.md",
        DOCS / "api.html",
        ROOT / "LICENSE",
        ROOT / "CHANGELOG.md",
        *(DOCS / "walkthrough" / f"{name}.md" for name in WALKTHROUGHS),
    ]
    assert [str(p.relative_to(ROOT)) for p in expected if not p.is_file()] == []


@pytest.mark.parametrize("path", _markdown_files(), ids=lambda p: str(p.relative_to(ROOT)))
def test_every_relative_link_resolves(path: Path) -> None:
    assert _broken_links(path) == []


def test_link_check_catches_a_missing_file_and_a_missing_heading(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    (tmp_path / "outside.md").write_text("# Outside\n")
    (repo / "other.md").write_text("# Other page\n\n## Known limits\n\n## Known limits\n")
    page = repo / "page.md"
    page.write_text(
        "# Probe\n\n[a](no-such-file.md) [b](#probe) [c](#nowhere) `[d](skip.md)`\n"
        "[e](other.md#known-limits-1) [f](other.md#known-limits-2) [g](../outside.md)\n"
        "```\n[h](in-a-code-block.md)\n```\n[i](https://example.com/x)\n"
    )
    assert _broken_links(page, root=repo) == [
        "no-such-file.md (no such file)",
        "#nowhere (no heading #nowhere)",
        "other.md#known-limits-2 (no heading #known-limits-2)",
        "../outside.md (outside the repository)",
    ]


def test_slugs_follow_github() -> None:
    assert _slug('Caps, cursors and "and N more"') == "caps-cursors-and-and-n-more"
    assert _slug("The `local` store: S3/GCS") == "the-local-store-s3gcs"


def test_readme_is_a_front_page() -> None:
    assert len(README.read_text().splitlines()) < 200


def test_readme_links_the_reference_material() -> None:
    links = set(_links(README.read_text()))
    for target in ["docs/README.md", "docs/deploy.md", "docs/api.html", "docs/adr/", "LICENSE"]:
        assert any(link.split("#")[0] == target for link in links), target
    assert "/api/v1/docs" in README.read_text()


def _adrs() -> list[Path]:
    return sorted(ADR_DIR.glob("[0-9][0-9][0-9][0-9]-*.md"))


def test_decision_records_are_numbered_from_one_without_gaps() -> None:
    numbers = [int(p.name[:4]) for p in _adrs()]
    assert len(numbers) >= 11
    assert numbers == list(range(1, len(numbers) + 1))
    assert all(re.fullmatch(r"\d{4}-[a-z0-9]+(-[a-z0-9]+)*\.md", p.name) for p in _adrs())


@pytest.mark.parametrize("path", _adrs(), ids=lambda p: p.name)
def test_every_decision_record_has_the_required_sections(path: Path) -> None:
    text = path.read_text()
    lines = text.splitlines()
    assert re.fullmatch(rf"# {int(path.name[:4])}\. \S.*", lines[0]), lines[0]
    headings = [line[3:].strip() for line in _prose_lines(text) if line.startswith("## ")]
    assert headings == ADR_HEADINGS
    sections = re.split(r"^## .*$", text, flags=re.MULTILINE)[1:]
    status, alternatives, consequences = sections[0], sections[3], sections[4]
    assert re.search(r"^(Accepted|Superseded by|Supersedes)\b", status.strip()), status
    assert re.search(r"\b\d{4}-\d{2}-\d{2}\b", status), "Status needs a YYYY-MM-DD date"
    assert re.search(r"^\|.*\|\s*$", alternatives, flags=re.MULTILINE), "Alternatives needs a table"
    assert "verdict" in alternatives.lower()
    assert "positive" in consequences.lower() and "negative" in consequences.lower()


def _command_tree() -> Any:
    """The CLI's command tree, the one `sentrel --help` prints (groups have `commands`)."""
    return typer.main.get_command(cli)


def _check_sentrel_line(rest: str) -> list[str]:
    """Problems with one `uv run sentrel <rest>` line: unknown commands or options."""
    end = SHELL_END.search(" " + rest)
    words = (" " + rest)[: end.start()].split() if end else rest.split()
    command = _command_tree()
    path = ["sentrel"]
    while hasattr(command, "commands") and words and not words[0].startswith("-"):
        sub = command.commands.get(words[0])
        if sub is None:
            return [f"`{' '.join(path)}` has no command `{words[0]}`"]
        path.append(words.pop(0))
        command = sub
    if hasattr(command, "commands"):
        return [f"`{' '.join(path)}` needs a subcommand"]
    options = {name for param in command.params for name in getattr(param, "opts", [])}
    options |= {name for param in command.params for name in getattr(param, "secondary_opts", [])}
    options.add("--help")
    problems = []
    for word in words:
        flag = word.strip("[]").split("=")[0]
        is_option = flag.startswith("--") or re.fullmatch(r"-[A-Za-z]", flag) is not None
        if is_option and flag not in options:
            problems.append(f"`{' '.join(path)}` has no option `{flag}`")
    return problems


def _sentrel_commands(line: str) -> list[str]:
    """The `<rest>` of every `uv run sentrel <rest>` in one shell line: indented, after a `$ `
    prompt, or after `export ...;` or `&&`. A comment ends the line."""
    line = SUBSTITUTION.sub("", line.strip())
    if line.startswith("#"):
        return []
    comment = re.search(r"\s#", line)
    line = line[: comment.start()] if comment else line
    found = []
    for segment in SEPARATOR.split(line):
        match = SENTREL_LINE.match(PROMPT.sub("", segment.strip()))
        if match:
            found.append(match.group(1))
    return found


def _sentrel_lines(path: Path) -> list[str]:
    return [rest for line in _code_lines(path.read_text()) for rest in _sentrel_commands(line)]


def test_command_check_catches_unknown_commands_and_options() -> None:
    assert _check_sentrel_line(" db upgrade") == []
    assert _check_sentrel_line(" seed --simulator-config x   # a comment --nope") == []
    assert _check_sentrel_line(" zorbify") == ["`sentrel` has no command `zorbify`"]
    assert _check_sentrel_line(" db") == ["`sentrel db` needs a subcommand"]
    assert _check_sentrel_line(" seed --zorb 1") == ["`sentrel seed` has no option `--zorb`"]
    assert _check_sentrel_line(" simulate -q") == ["`sentrel simulate` has no option `-q`"]
    assert _check_sentrel_line(" scenario start room-warming --minutes -20") == []


def test_command_lines_are_found_in_every_shell_shape() -> None:
    assert _sentrel_commands("SENTREL_SEED_PASSWORD=<choose one> uv run sentrel seed --zorb") == [
        " seed --zorb"
    ]
    assert _sentrel_commands("    uv run sentrel db upgrade") == [" db upgrade"]
    assert _sentrel_commands("$ uv run sentrel db upgrade") == [" db upgrade"]
    assert _sentrel_commands("export X=1; uv run sentrel seed") == [" seed"]
    assert _sentrel_commands("uv run sentrel db upgrade && uv run sentrel seed") == [
        " db upgrade",
        " seed",
    ]
    assert _sentrel_commands("# uv run sentrel zorbify") == []
    assert _sentrel_commands("uv run sentrel seed   # then uv run sentrel zorbify") == [" seed"]
    assert _sentrel_commands("KEY=$(uv run sentrel zorbify) uv run sentrel seed") == [" seed"]


def test_every_sentrel_command_shown_exists() -> None:
    shown = {p: _sentrel_lines(p) for p in _markdown_files()}
    assert sum(len(lines) for lines in shown.values()) >= 20, "too few commands found to trust"
    problems = [
        f"{p.relative_to(ROOT)}: {problem}"
        for p, lines in shown.items()
        for line in lines
        for problem in _check_sentrel_line(line)
    ]
    assert problems == []


def test_api_reference_renders_the_committed_schema_with_a_pinned_redoc() -> None:
    page = (DOCS / "api.html").read_text()
    spec = re.search(r"spec-url=\"([^\"]+)\"", page)
    assert spec is not None
    assert (DOCS / spec.group(1)).resolve() == (ROOT / "ui" / "openapi.json").resolve()
    script = re.search(r"<script[^>]*src=\"([^\"]+)\"[^>]*>", page)
    assert script is not None
    assert re.fullmatch(
        r"https://cdn\.jsdelivr\.net/npm/redoc@\d+\.\d+\.\d+/bundles/redoc\.standalone\.js",
        script.group(1),
    )
    assert re.search(r"integrity=\"sha384-[A-Za-z0-9+/=]+\"", script.group(0))
    assert 'crossorigin="anonymous"' in script.group(0)


def _section(text: str, heading: str) -> str:
    """The body of the ``## heading`` section, up to the next ``## ``."""
    match = re.search(rf"^## {re.escape(heading)}\n(.*?)(?=^## |\Z)", text, re.M | re.S)
    assert match is not None, heading
    return match.group(1)


def test_runbook_backs_up_before_each_update_and_rolls_back_past_a_migration() -> None:
    runbook = (DOCS / "deploy.md").read_text()
    updates = _section(runbook, "Updates")
    assert "pg_dump" in updates, "the update must start with a backup"
    assert updates.index("pg_dump") < updates.index("public up -d --build")
    rollback = _section(runbook, "Rollback")
    # Old code cannot run `db upgrade` against a newer revision: two ways back, chosen by
    # whether the release's migrations are expand-only.
    assert "expand-only" in rollback
    assert "--no-deps" in rollback
    assert "pg_restore" in rollback
    assert rollback.index("pg_restore") < rollback.rindex("public up -d --build")


def test_the_demo_variant_of_the_scenario_commands_is_documented() -> None:
    # In the demo the control endpoint listens on the simulator container's loopback.
    command = "docker compose --profile demo exec simulator sentrel scenario"
    assert command in (DOCS / "README.md").read_text()
    assert command in (DOCS / "walkthrough" / "assistant-ui-scenarios.md").read_text()


def test_readme_says_a_kept_volume_keeps_its_passwords() -> None:
    assert "existing users keep theirs" in README.read_text()
