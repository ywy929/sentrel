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

Modes: the tracked files are scanned from the working tree; with --range A..B they are read
from B's tree instead (what is being pushed, whatever is checked out), and each commit in the
range is scanned too: its author, committer, message and every line it adds, labelled
`commit <short sha> path:line`, so a word added and removed again inside the range is still
caught. A zero or empty A means every commit not on any remote, or the whole history with --ci.
--bundle DIR scans a built directory. --history is a one-off for before the repository goes
public: it scans every blob and every commit ever recorded, in all refs. It is slow and is not
used by CI or the hook. Files are read as UTF-8, except that a UTF-16 or UTF-32 byte-order mark
selects that decoding (checked before the binary probe, since wide text is full of NULs); in
--range mode a BOM-marked wide file that a commit adds or changes is scanned as a whole blob,
because git's diff calls it binary and lists no added lines for it. A
UTF-16 or UTF-32 file with no BOM cannot be told from binary: it stays "binary" and is
skipped. A file whose first 8000 bytes hold a NUL is binary and skipped; files over 5 MB are
skipped with a warning.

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
# UTF-32 first: its little-endian BOM begins with the UTF-16 little-endian one.
WIDE_BOMS = (
    (b"\xff\xfe\x00\x00", "utf-32"),
    (b"\x00\x00\xfe\xff", "utf-32"),
    (b"\xff\xfe", "utf-16"),
    (b"\xfe\xff", "utf-16"),
)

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

    def text(
        self, label: str, text: str, *, lines: bool = True, numbers: list[int] | None = None
    ) -> None:
        """Scan ``text``; a hit is labelled with its line, or with ``numbers[line - 1]``."""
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
            line = text.count(chr(10), 0, offset) + 1
            if numbers is not None:
                line = numbers[line - 1]
            where = f"{label}:{line}" if lines else label
            print(f"{where}: matched {redacted}")
            self.hits += 1

    def data(self, label: str, data: bytes) -> None:
        encoding = next((name for bom, name in WIDE_BOMS if data.startswith(bom)), "utf-8")
        if encoding == "utf-8" and b"\0" in data[:BINARY_PROBE]:
            return
        if len(data) > MAX_BYTES:
            print(f"leak check: skipping {label}: over 5 MB", file=sys.stderr)
            return
        self.text(label, data.decode(encoding, errors="replace"))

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
        # git's own message can quote a ref or path, and a ref name can hold a forbidden word.
        raise CannotCheck(f"leak check: git {args[0]} failed (exit {result.returncode})")
    return result.stdout


def git_ok_input(*args: str, data: str) -> bytes:
    result = git(*args, data=data.encode())
    if result.returncode != 0:
        raise CannotCheck(f"leak check: git {args[0]} failed")
    return result.stdout


def commit_text(sha: str) -> str:
    return git_ok("show", "-s", "--format=%an%n%ae%n%cn%n%ce%n%B", sha).decode(
        "utf-8", errors="replace"
    )


def range_tip(range_spec: str) -> str:
    return range_spec.partition("..")[2] or "HEAD"


def commits_in(range_spec: str, ci: bool) -> list[str]:
    before = range_spec.partition("..")[0]
    after = range_tip(range_spec)
    if before.strip(ZERO):
        result = git("rev-list", f"{before}..{after}")
        if result.returncode == 0:
            return result.stdout.decode().split()
        if not ci:
            if git("cat-file", "-e", f"{before}^{{commit}}").returncode != 0:
                raise CannotCheck(
                    "leak check: the range base is not in this clone (someone else pushed?); "
                    "run git fetch, then push again"
                )
            git_ok("rev-list", f"{before}..{after}")
    # No usable base (a new branch, or, in CI, a base this clone lacks).
    if ci:
        return git_ok("rev-list", after).decode().split()
    return git_ok("rev-list", after, "--not", "--remotes").decode().split()


def scan_tree(scanner: Scanner, rev: str) -> None:
    """Every file in ``rev``'s tree, read from git rather than the working tree."""
    listing = git_ok("ls-tree", "-r", "-l", "-z", rev).decode("utf-8", errors="replace")
    wanted: list[tuple[str, str]] = []
    for entry in filter(None, listing.split("\0")):
        meta, _, path = entry.partition("\t")
        _, kind, sha, size = meta.split()
        if kind != "blob":
            continue
        if not size.isdigit():  # git prints BAD for a blob this clone does not have
            raise CannotCheck(f"leak check: cannot read {path}: its blob is missing")
        if int(size) > MAX_BYTES:
            print(f"leak check: skipping {path}: over 5 MB", file=sys.stderr)
            continue
        wanted.append((sha, path))
    blobs = read_blobs([sha for sha, _ in wanted], [path for _, path in wanted])
    for (_, path), blob in zip(wanted, blobs, strict=True):
        scanner.data(path, blob)


def read_blobs(shas: list[str], labels: list[str]) -> list[bytes]:
    """The content of each blob, from one ``git cat-file --batch``; anything short of a full
    answer (a missing blob, truncated output) is "cannot check", never a clean result."""
    out = git("cat-file", "--batch", data="".join(f"{sha}\n" for sha in shas).encode())
    if out.returncode != 0:
        raise CannotCheck("leak check: git cat-file failed")
    data, at = out.stdout, 0
    blobs: list[bytes] = []
    for label in labels:
        header_end = data.find(b"\n", at)
        header = data[at:header_end].split() if header_end >= 0 else []
        if len(header) != 3 or not header[2].isdigit():
            raise CannotCheck(f"leak check: cannot read {label}: git cat-file gave no content")
        size = int(header[2])
        if header_end + 1 + size > len(data):
            raise CannotCheck(f"leak check: cannot read {label}: git cat-file output is cut short")
        blobs.append(data[header_end + 1 : header_end + 1 + size])
        at = header_end + 1 + size + 1
    return blobs


def scan_added_wide_blobs(scanner: Scanner, shas: list[str]) -> None:
    """Blobs each commit adds or changes that start with a UTF-16 or UTF-32 byte-order mark.

    ``git log -p`` calls such a file binary and prints no lines, so a word added and removed
    again inside the range would go unseen. The whole blob is scanned instead."""
    if not shas:
        return
    out = git(
        "-c",
        "core.quotePath=false",
        "log",
        "--stdin",
        "--no-walk=unsorted",
        "--raw",
        "--numstat",
        "--no-abbrev",
        "--no-color",
        "--no-ext-diff",
        "--diff-filter=AM",
        "--diff-merges=first-parent",
        "--format=commit %H",
        data="".join(f"{sha}\n" for sha in shas).encode(),
    )
    if out.returncode != 0:
        raise CannotCheck("leak check: git log failed")
    sha = ""
    raw: list[tuple[str, str, str]] = []
    binary: set[tuple[str, str]] = set()
    for line in out.stdout.decode("utf-8", errors="replace").split("\n"):
        if line.startswith("commit "):
            sha = line.split()[1]
        elif line.startswith(":"):
            meta, _, path = line.partition("\t")
            fields = meta.split()
            if fields[1] != "160000" and set(fields[3]) != {"0"}:
                raw.append((sha, fields[3], path))
        elif line.startswith("-\t-\t"):  # numstat: git calls this file binary
            binary.add((sha, line[4:]))
    found = {blob: (c, path) for c, blob, path in raw if (c, path) in binary}
    if not found:
        return
    shas = list(found)
    probe = git_ok_input(
        "cat-file", "--batch-check=%(objectsize)", data="".join(f"{b}\n" for b in shas)
    )
    sizes = probe.decode().split()
    if len(sizes) != len(shas) or not all(size.isdigit() for size in sizes):
        raise CannotCheck("leak check: cannot read an added file: its blob is missing")
    shas = [b for b, size in zip(shas, sizes, strict=True) if int(size) <= MAX_BYTES]
    blobs = read_blobs(shas, [found[b][1] for b in shas])
    for blob_sha, blob in zip(shas, blobs, strict=True):
        if any(blob.startswith(bom) for bom, _ in WIDE_BOMS):
            commit_sha, path = found[blob_sha]
            scanner.data(f"commit {commit_sha[:7]} {path}", blob)


HUNK = re.compile(r"^@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def scan_added_lines(scanner: Scanner, shas: list[str]) -> None:
    """The lines each commit adds (a merge: against its first parent), one file at a time."""
    if not shas:
        return
    out = git(
        "log",
        "--stdin",
        "--no-walk=unsorted",
        "-p",
        "-U0",
        "--no-color",
        "--no-ext-diff",
        "--diff-merges=first-parent",
        "--format=commit %H",
        data="".join(f"{sha}\n" for sha in shas).encode(),
    )
    if out.returncode != 0:
        raise CannotCheck("leak check: git log failed")
    sha = path = ""
    old = new = number = 0
    added: list[str] = []
    numbers: list[int] = []

    def flush() -> None:
        if added:
            scanner.text(f"commit {sha[:7]} {path}", "\n".join(added), numbers=list(numbers))
        added.clear()
        numbers.clear()

    for line in out.stdout.decode("utf-8", errors="replace").split("\n"):
        if old or new:  # inside a hunk: exactly its counted lines
            if line.startswith("+"):
                added.append(line[1:])
                numbers.append(number)
                number, new = number + 1, new - 1
            elif line.startswith("-"):
                old -= 1
            continue
        if line.startswith("commit "):
            flush()
            sha = line.split()[1]
        elif line.startswith("+++ "):
            flush()
            path = line[4:].removeprefix("b/")
        elif hunk := HUNK.match(line):
            old = 1 if hunk.group(1) is None else int(hunk.group(1))
            number = int(hunk.group(2))
            new = 1 if hunk.group(3) is None else int(hunk.group(3))
    flush()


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
    if args.range_spec:
        commits = commits_in(args.range_spec, args.ci)
        scan_tree(scanner, range_tip(args.range_spec))
    else:
        names = git_ok("ls-files", "-z").decode("utf-8", errors="replace").split("\0")
        for name in names:
            if name:
                scanner.file(root, Path(name))
    for bundle in args.bundle:
        directory = Path(bundle)
        for path in sorted(p for p in directory.rglob("*") if p.is_file()):
            scanner.file(directory, path.relative_to(directory))
    if args.range_spec:
        for sha in commits:
            scanner.text(f"commit {sha[:7]}", commit_text(sha), lines=False)
        scan_added_lines(scanner, commits)
        scan_added_wide_blobs(scanner, commits)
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
