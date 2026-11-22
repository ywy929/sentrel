# 3. Testcontainers over CI service containers

## Status

Accepted, 2026-11-22.

## Context

Most of what sentrel promises lives in Postgres and EMQX: forced row-level security, monthly
partitions, conditional updates for alarms and commands, the broker's HTTP authentication and
ACL. Fakes of either would test the fakes. The tests need the real servers, configured the way
the deploy configures them, and the same command must work on a laptop and in CI.

GitHub Actions offers service containers for this, declared in the workflow. They start before
the job's steps, so before the checkout, and exist only in CI.

## Decision

Tests start their own containers with testcontainers:

- Postgres `postgres:16-alpine` (the image compose uses) in `tests/conftest.py`, migrated once
  per session;
- EMQX `emqx/emqx:5.8.9` in `tests/emqx.py`, mounted with the repository's own
  `docker/emqx/emqx.conf` and `acl.conf`, the files compose mounts;
- MinIO for the S3 blob store test.

CI's `python` and `e2e` jobs run the same `uv run pytest` commands as a developer, on runners
with Docker installed; the workflow declares no `services:`. Tests that start EMQX carry the
`e2e` marker and run in their own pytest process (the `e2e` job), to bound memory, and
`tests/test_e2e_marker_guard.py` fails the run if a test uses the broker fixture without it.

## Alternatives

| Option | Verdict |
| --- | --- |
| CI service containers | Rejected: CI-only, start before checkout (awkward to mount the repo's EMQX config), and local runs would need a second setup. |
| `docker compose up` before the tests | Rejected: shared, long-lived state between runs, fixed host ports, and a separate step to remember. |
| SQLite or in-memory fakes | Rejected: no row-level security, no partitions, different locking. |
| Mocked broker | Rejected: would not test EMQX's authentication call or ACL, which are part of the contract. |

## Consequences

Positive:

- One command, the same locally and in CI; the gate in the README is exactly what CI runs.
- Each run starts from fresh containers; no state leaks between runs.
- The broker is tested with the deploy's own configuration files.

Negative:

- Docker must be running (and reachable through `DOCKER_HOST` when its socket is not the
  default) for any database test.
- The first run pulls images, and each pass pays container start-up.
- Two pytest passes instead of one, to keep memory bounded.

## Revisit if

- CI has to move to runners without Docker.
- Container start-up comes to dominate the suite's run time.
- A matrix of Postgres or EMQX versions is needed.
