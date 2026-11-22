#!/usr/bin/env python3
"""Block forbidden words and secret-shaped strings before anything is pushed.

The word list lives outside the repository (--words, $SENTREL_LEAK_WORDS_FILE, or
~/.config/sentrel/leak-words.txt): one term per line, '#' starts a comment, matching is
case-insensitive, and a line 're:<regex>' is a regular expression. Whitespace inside a term
matches any run of whitespace, '_' or '-'; a term that starts or ends with a letter only
matches when the neighbouring character is not a letter (so zorblat_x and zorblat2 match).
Hits print as `path:line: matched <first letter>…(<length>)`, so logs never contain a term.

Secret-shape patterns always run, with or without a word list. scripts/leak_allow.txt lists
exact placeholder strings that the shape patterns ignore (never word terms).

Modes: the tracked files are always scanned; --range A..B also scans the author, committer and
message of those commits (a zero or empty A means every commit not on any remote, or the whole
history with --ci); --bundle DIR scans a built directory. --history is a one-off for before the
repository goes public: it scans every blob and every commit ever recorded, in all refs. It is
slow and is not used by CI or the hook. Files are read as UTF-8 (UTF-16 is not decoded); a file
whose first 8000 bytes hold a NUL is binary and skipped; files over 5 MB are skipped with a
warning.

Exit codes: 0 clean, 1 hits, 2 cannot check (no word list, bad pattern, not a git repo, git
failure, missing bundle directory). Standard library only.
"""

from __future__ import annotations

import argparse
import os
import re
import subprocess
import sys
from pathlib import Path

DEFAULT_WORDS = "~/.config/sentrel/leak-words.txt"
ALLOW_FILE = "scripts/leak_allow.txt"
MAX_BYTES = 5_000_000
BINARY_PROBE = 8000
ZERO = "0"

SHAPES = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----"),
    re.compile(r"[\w.+-]+@[\w.-]+\.iam\.gserviceaccount\.com"),
    re.compile(r"https?://[\w.-]+\.run\.app\b"),
    re.compile(r"\bAKIA[0-9A-Z]{16}\b"),
    re.compile(r"\beyJhIjoi[A-Za-z0-9+/=_-]{20,}"),
    re.compile(r"\b(?:ghp_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{22,})"),
]


class CannotCheck(Exception):
    """The check could not run to completion; the exit code is 2."""


def compile_term(line: str) -> re.Pattern[str]:
    parts = [re.escape(part) for part in line.split()]
    body = r"[\s_-]+".join(parts)
    left = r"(?<![A-Za-z])" if line[0].isalpha() else ""
    right = r"(?![A-Za-z])" if line[-1].isalpha() else ""
    return re.compile(left + body + right, re.IGNORECASE)


def load_terms(path: Path) -> list[tuple[int, re.Pattern[str]]]:
    terms: list[tuple[int, re.Pattern[str]]] = []
    for number, raw in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        try:
            if line.startswith("re:"):
                pattern = re.compile(line[3:], re.IGNORECASE)
                if any(m.end() == m.start() for m in pattern.finditer("a b-1 \n")):
                    raise re.error("matches empty")
            else:
                pattern = compile_term(line)
        except re.error:
            raise CannotCheck(
                f"leak check: invalid pattern on line {number} of the word list"
            ) from None
        terms.append((number, pattern))
    return terms


def redact(text: str) -> str:
    return f"{text[:1]}…({len(text)})"


class Scanner:
    def __init__(self, terms: list[tuple[int, re.Pattern[str]]], allow: set[str]) -> None:
        self.terms = terms
        self.allow = allow
        self.hits = 0

    def text(self, label: str, text: str, *, lines: bool = True) -> None:
        found: list[tuple[int, str]] = []
        for number, pattern in self.terms:
            for match in pattern.finditer(text):
                if not match.group(0):
                    raise CannotCheck(
                        f"leak check: invalid pattern on line {number} of the word list"
                    )
                found.append((match.start(), redact(match.group(0))))
        for pattern in SHAPES:
            for match in pattern.finditer(text):
                if match.group(0) not in self.allow:
                    found.append((match.start(), redact(match.group(0))))
        for offset, redacted in sorted(found):
            where = f"{label}:{text.count(chr(10), 0, offset) + 1}" if lines else label
            print(f"{where}: matched {redacted}")
            self.hits += 1

    def data(self, label: str, data: bytes) -> None:
        if b"\0" in data[:BINARY_PROBE]:
            return
        if len(data) > MAX_BYTES:
            print(f"leak check: skipping {label}: over 5 MB", file=sys.stderr)
            return
        self.text(label, data.decode("utf-8", errors="replace"))

    def file(self, root: Path, path: Path) -> None:
        try:
            if (root / path).stat().st_size > MAX_BYTES:
                print(f"leak check: skipping {path}: over 5 MB", file=sys.stderr)
                return
            data = (root / path).read_bytes()
        except OSError:
            return
        self.data(str(path), data)


def git(*args: str, data: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(["git", *args], capture_output=True, input=data)


def git_ok(*args: str) -> bytes:
    result = git(*args)
    if result.returncode != 0:
        first = (result.stderr.decode("utf-8", errors="replace").splitlines() or ["git failed"])[0]
        raise CannotCheck(f"leak check: git {args[0]} failed: {first}")
    return result.stdout


def commit_text(sha: str) -> str:
    return git_ok("show", "-s", "--format=%an%n%ae%n%cn%n%ce%n%B", sha).decode(
        "utf-8", errors="replace"
    )


def commits_in(range_spec: str, ci: bool) -> list[str]:
    before, _, after = range_spec.partition("..")
    after = after or "HEAD"
    if before.strip(ZERO):
        result = git("rev-list", f"{before}..{after}")
        if result.returncode == 0:
            return result.stdout.decode().split()
        if not ci:
            git_ok("rev-list", f"{before}..{after}")
    # No usable base (a new branch, or, in CI, a base this clone lacks).
    if ci:
        return git_ok("rev-list", after).decode().split()
    return git_ok("rev-list", after, "--not", "--remotes").decode().split()


def scan_history(scanner: Scanner) -> None:
    listing = git_ok(
        "cat-file", "--batch-all-objects", "--batch-check=%(objecttype) %(objectname)"
    ).decode()
    blobs = [line.split()[1] for line in listing.splitlines() if line.startswith("blob ")]
    for sha in blobs:
        scanner.data(f"blob {sha[:7]}", git_ok("cat-file", "blob", sha))
    for sha in git_ok("rev-list", "--all").decode().split():
        scanner.text(f"commit {sha[:7]}", commit_text(sha), lines=False)


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument("--words", help="word list file")
    parser.add_argument("--range", dest="range_spec", help="scan commits in A..B")
    parser.add_argument("--bundle", action="append", default=[], help="also scan this directory")
    parser.add_argument("--history", action="store_true", help="scan every blob and commit ever")
    parser.add_argument("--ci", action="store_true", help="warn instead of failing without a list")
    args = parser.parse_args()

    try:
        return run(args)
    except CannotCheck as error:
        print(error, file=sys.stderr)
        return 2


def run(args: argparse.Namespace) -> int:
    words_path = Path(
        args.words or os.environ.get("SENTREL_LEAK_WORDS_FILE") or DEFAULT_WORDS
    ).expanduser()
    terms = load_terms(words_path) if words_path.is_file() else []
    missing = f"leak check: no word list at {words_path}; set SENTREL_LEAK_WORDS_FILE"

    top = git("rev-parse", "--show-toplevel")
    if top.returncode != 0:
        raise CannotCheck("leak check: not inside a git repository")
    root = Path(top.stdout.decode().strip())
    for bundle in args.bundle:
        if not Path(bundle).is_dir():
            raise CannotCheck(f"leak check: bundle directory {bundle} does not exist")

    allow: set[str] = set()
    allow_path = root / ALLOW_FILE
    if allow_path.is_file():
        allow = {
            line.strip()
            for line in allow_path.read_text(encoding="utf-8").splitlines()
            if line.strip() and not line.startswith("#")
        }

    scanner = Scanner(terms, allow)
    names = git_ok("ls-files", "-z").decode("utf-8", errors="replace").split("\0")
    for name in names:
        if name:
            scanner.file(root, Path(name))
    for bundle in args.bundle:
        directory = Path(bundle)
        for path in sorted(p for p in directory.rglob("*") if p.is_file()):
            scanner.file(directory, path.relative_to(directory))
    if args.range_spec:
        for sha in commits_in(args.range_spec, args.ci):
            scanner.text(f"commit {sha[:7]}", commit_text(sha), lines=False)
    if args.history:
        scan_history(scanner)

    if not terms:
        if args.ci:
            print(f"::warning::{missing}; only secret shapes were checked")
        else:
            print(missing, file=sys.stderr)
    if scanner.hits:
        print(f"leak check: {scanner.hits} hit(s)", file=sys.stderr)
    if not terms and not args.ci:
        return 2
    if scanner.hits:
        return 1
    if terms:
        print("leak check: ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
