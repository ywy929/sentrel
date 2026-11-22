#!/usr/bin/env python3
"""Block forbidden words and secret-shaped strings before anything is pushed.

The word list lives outside the repository (--words, $SENTREL_LEAK_WORDS_FILE, or
~/.config/sentrel/leak-words.txt): one term per line, '#' starts a comment, matching is
case-insensitive, and a line 're:<regex>' is a regular expression. Hits print as
`path:line: matched <first letter>…(<length>)`, so logs never contain the term itself.
Standard library only.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

DEFAULT_WORDS = "~/.config/sentrel/leak-words.txt"
ALLOW_FILE = "scripts/leak_allow.txt"
RECENT_COMMITS = 50

SHAPES = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"[\w.+-]+@[\w.-]+\.iam\.gserviceaccount\.com"),
    re.compile(r"https?://[\w.-]+\.run\.app\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\beyJhIjoi[A-Za-z0-9+/=_-]{20,}"),
    re.compile(r"\b(?:ghp_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})"),
]


def load_terms(path: Path) -> list[re.Pattern[str]]:
    terms: list[re.Pattern[str]] = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("re:"):
            terms.append(re.compile(line[3:], re.IGNORECASE))
            continue
        left = r"\b" if re.match(r"\w", line[0]) else ""
        right = r"\b" if re.match(r"\w", line[-1]) else ""
        terms.append(re.compile(left + re.escape(line) + right, re.IGNORECASE))
    return terms


def redact(text: str) -> str:
    return f"{text[0]}…({len(text)})"


def scan_text(
    text: str, terms: list[re.Pattern[str]], allow: set[str]
) -> Iterator[tuple[int, str]]:
    for number, line in enumerate(text.splitlines(), start=1):
        for pattern in [*terms, *SHAPES]:
            for match in pattern.finditer(line):
                if match.group(0) not in allow:
                    yield number, redact(match.group(0))


def git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *args], capture_output=True, text=True, encoding="utf-8")


def read_text(path: Path) -> str | None:
    try:
        data = path.read_bytes()
    except OSError:
        return None
    if b"\0" in data:
        return None
    return data.decode("utf-8", errors="replace")


def scan_files(paths: list[Path], root: Path, terms: list, allow: set[str]) -> int:
    hits = 0
    for path in paths:
        text = read_text(root / path)
        if text is None:
            continue
        for number, redacted in scan_text(text, terms, allow):
            print(f"{path}:{number}: matched {redacted}")
            hits += 1
    return hits


def tracked_files() -> list[Path]:
    out = git("ls-files", "-z").stdout
    return [Path(name) for name in out.split("\0") if name]


def bundle_files(bundle: Path) -> list[Path]:
    return sorted(p for p in bundle.rglob("*") if p.is_file())


def commits_in(range_spec: str) -> list[str]:
    before, _, after = range_spec.partition("..")
    after = after or "HEAD"
    if before.strip("0"):
        result = git("rev-list", f"{before}..{after}")
        if result.returncode == 0:
            return result.stdout.split()
    # A new branch (all-zero base) or a base this clone lacks: look at the recent history.
    result = git("rev-list", f"--max-count={RECENT_COMMITS}", after)
    return result.stdout.split() if result.returncode == 0 else []


def scan_commits(range_spec: str, terms: list, allow: set[str]) -> int:
    hits = 0
    for sha in commits_in(range_spec):
        message = git("show", "-s", "--format=%B", sha).stdout
        for _number, redacted in scan_text(message, terms, allow):
            print(f"commit {sha[:7]}: matched {redacted}")
            hits += 1
    return hits


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--words", help="word list file")
    parser.add_argument("--range", dest="range_spec", help="scan commit messages in A..B")
    parser.add_argument("--bundle", action="append", default=[], help="also scan this directory")
    parser.add_argument("--ci", action="store_true", help="warn instead of failing without a list")
    args = parser.parse_args()

    words_path = Path(
        args.words or os.environ.get("SENTREL_LEAK_WORDS_FILE") or DEFAULT_WORDS
    ).expanduser()
    terms = load_terms(words_path) if words_path.is_file() else []
    if not terms:
        message = f"leak check: no word list at {words_path}; set SENTREL_LEAK_WORDS_FILE"
        if args.ci:
            print(f"::warning::{message}; skipping the leak check")
            return 0
        print(message, file=sys.stderr)
        return 2

    top = git("rev-parse", "--show-toplevel").stdout.strip() or "."
    root = Path(top)
    allow_path = root / ALLOW_FILE
    allow: set[str] = set()
    if allow_path.is_file():
        allow = {
            line.strip()
            for line in allow_path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.startswith("#")
        }

    hits = scan_files(tracked_files(), root, terms, allow)
    for bundle in args.bundle:
        directory = Path(bundle)
        files = [p.relative_to(directory) for p in bundle_files(directory)]
        hits += scan_files(files, directory, terms, allow)
    if args.range_spec:
        hits += scan_commits(args.range_spec, terms, allow)

    if hits:
        print(f"leak check: {hits} hit(s)", file=sys.stderr)
        return 1
    print("leak check: ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
