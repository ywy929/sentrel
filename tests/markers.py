"""The collection guard that keeps tests starting the EMQX broker out of the fast pass."""

from collections.abc import Iterable

import pytest


def unmarked_broker_items(items: Iterable[pytest.Item]) -> list[str]:
    """Node ids of collected tests that use the ``broker`` fixture without the ``e2e`` marker."""
    return [
        item.nodeid
        for item in items
        if "broker" in getattr(item, "fixturenames", ()) and item.get_closest_marker("e2e") is None
    ]
