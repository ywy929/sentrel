# 10. The leak-check word list outside the repository

## Status

Accepted, 2026-11-22.

## Context

This repository is public. A few terms must never appear in it: not in a file, a commit
message, an author line or the built UI. A check that blocks them needs the list of terms, and
a list committed to the repository would publish exactly what it protects. Secret-shaped
strings (private keys, cloud credentials, access tokens) need blocking too, and those patterns
are safe to publish.

## Decision

`scripts/leak_check.py` (standard library only) runs two kinds of check:

- **Words**, from a list kept outside every repository: `--words`, else
  `$SENTREL_LEAK_WORDS_FILE`, else `~/.config/sentrel/leak-words.txt`. One term per line, `#`
  starts a comment, matching is case-insensitive, and `re:` marks a regular expression. A hit
  prints as the path, line, first letter and length, so a log never contains a term.
- **Shapes**, always, with or without a list: private-key headers, Google service-account
  addresses, Cloud Run service URLs, AWS access-key ids, Cloudflare tunnel tokens and GitHub
  tokens. `scripts/leak_allow.txt` lists exact placeholders that the shapes ignore (never words).

It scans the tracked files; with `--range A..B`, the files of `B` (what is pushed, not what is
checked out) and each commit's message, identities and added lines, so a word added and
removed inside the range is still caught; a built directory (`--bundle ui/dist`); or, once
before going public, every blob ever recorded (`--history`). It runs:

- before every push, from the hook `scripts/install-hooks.sh` installs, once per pushed ref
  with that ref's range;
- in CI's `leak` job, which reads the list from the repository secret `SENTREL_LEAK_WORDS`.

Without a list, a local run exits 2 (it cannot check). In CI (`--ci`) it warns instead and
still runs the shapes, so forks and fresh clones are not blocked. `tests/test_leak_check.py`
uses invented words.

## Alternatives

| Option | Verdict |
| --- | --- |
| Commit the word list | Rejected: publishes the terms it protects. |
| Commit hashes of the terms | Rejected: short words are easy to brute-force, and regular expressions cannot be hashed. |
| A general secret scanner alone | Rejected: finds secret shapes, not project-specific words; the shapes here cover what is needed. |
| Review by eye before each push | Rejected: misses things, and never sees the built bundle. |

## Consequences

Positive:

- The terms never enter the repository, its history or CI logs.
- The same check runs in the hook and in CI, over files, commit messages and the built UI.

Negative:

- A clone without the list checks shapes only; the word check is only as good as the machines
  that hold the list, which are kept in step by hand.
- A workflow change in a same-repository pull request could read the secret; acceptable for a
  single-maintainer repository.
- Letter-boundary matching gives occasional false positives on compound identifiers.

## Revisit if

- Other people get write access: the list then needs a shared, access-controlled home.
- The platform's own push protection can hold custom terms privately.
