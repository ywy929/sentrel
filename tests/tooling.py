"""One rule for tests that need a tool the runner may lack: skip locally, never in CI."""

import os

import pytest


def skip_unless_tool(available: bool, reason: str) -> pytest.MarkDecorator:
    """Skip when ``available`` is false, except in CI (GitHub sets ``CI=true``): there a missing
    tool must fail the test rather than silently turn a guard off."""
    return pytest.mark.skipif(not os.environ.get("CI") and not available, reason=reason)
