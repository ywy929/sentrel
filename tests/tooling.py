"""One rule for tests that need a tool the runner may lack: skip locally, never in CI."""

import os

import pytest

from sentrel.settings import Settings


def skip_unless_tool(available: bool, reason: str) -> pytest.MarkDecorator:
    """Skip when ``available`` is false, except in CI (GitHub sets ``CI=true``): there a missing
    tool must fail the test rather than silently turn a guard off."""
    return pytest.mark.skipif(not os.environ.get("CI") and not available, reason=reason)


# Valid outside local except for what a test overrides, so only the field under test is weak.
OUTSIDE_LOCAL: dict[str, object] = {
    "env": "prod",
    "jwt_secret": "j" * 40,
    "forwarder_secret": "f" * 40,
    "broker_auth_secret": "b" * 40,
    "scheduler_secret": "s" * 40,
    "commander_secret": "c" * 40,
    "blob_signing_secret": "l" * 40,
    "blob_store": "s3",
    "blob_bucket": "bkt",
}


def outside_local(env: str = "prod", *, s3: bool = True, **overrides: object) -> Settings:
    """Settings for ``env`` built from ``OUTSIDE_LOCAL``; ``s3=False`` leaves the blob store out."""
    base = dict(OUTSIDE_LOCAL)
    if not s3:
        del base["blob_store"], base["blob_bucket"]
    return Settings(_env_file=None, **(base | {"env": env} | overrides))  # type: ignore[arg-type]
