"""The collection guard that keeps broker-fixture tests out of the fast pass."""

from types import SimpleNamespace
from typing import cast

import pytest

from tests.markers import unmarked_broker_items


def _item(nodeid: str, fixtures: list[str], marked: bool) -> pytest.Item:
    return cast(
        pytest.Item,
        SimpleNamespace(
            nodeid=nodeid,
            fixturenames=fixtures,
            get_closest_marker=lambda name: object() if marked and name == "e2e" else None,
        ),
    )


def test_guard_reports_broker_tests_without_the_e2e_marker() -> None:
    items = [
        _item("a::unmarked", ["broker", "client"], marked=False),
        _item("a::marked", ["broker"], marked=True),
        _item("a::plain", ["client"], marked=False),
    ]
    assert unmarked_broker_items(items) == ["a::unmarked"]


def test_every_collected_broker_test_is_marked(request: pytest.FixtureRequest) -> None:
    assert unmarked_broker_items(request.session.items) == []
