"""The rule grammar: pure parsing, validation against a channel set, and matching."""

import pytest

from sentrel.alarms.rules import (
    AlarmRuleSpec,
    ParsedCondition,
    matches,
    parse_condition,
    validate_rules,
)
from sentrel.catalogue.spec import ChannelSpec

CHANNELS = [
    ChannelSpec(key="air.temperature", data_type="number", unit="°C"),
    ChannelSpec(key="count", data_type="integer"),
    ChannelSpec(key="door.open", data_type="boolean"),
    ChannelSpec(key="label", data_type="string"),
]


def _check(condition: str) -> ParsedCondition:
    parsed = parse_condition(condition)
    validate_rules([AlarmRuleSpec(key="r", condition=condition)], CHANNELS)
    return parsed


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("air.temperature > 8", ParsedCondition("air.temperature", ">", 8.0)),
        ("air.temperature<=-18.5", ParsedCondition("air.temperature", "<=", -18.5)),
        ("  air.temperature   <   8  ", ParsedCondition("air.temperature", "<", 8.0)),
        ("count == 3", ParsedCondition("count", "==", 3)),
        ("count >= 3", ParsedCondition("count", ">=", 3.0)),
        ("door.open == true", ParsedCondition("door.open", "==", True)),
        ("door.open==false", ParsedCondition("door.open", "==", False)),
    ],
)
def test_parse_condition(text: str, expected: ParsedCondition) -> None:
    assert _check(text) == expected


@pytest.mark.parametrize(
    "text",
    [
        "air.temperature == 8.5",
        "air.temperature == 8",  # == only on integer channels
        "count == 3.5",
        "door.open > 1",
        "door.open == yes",
        "door.open == 1",
        "== 3",
        "air.temperature > 1e3",
        "air.temperature > nan",
        "air.temperature > inf",
        "air.temperature >> 2",
        "air.temperature > +2",
        "air.temperature > .5",
        "air.temperature > 5.",
        "",
        "   ",
        "missing.channel > 1",
        "label == true",
        "label > 1",
        "air.temperature > 1 2",
    ],
)
def test_parse_condition_refused(text: str) -> None:
    with pytest.raises(ValueError):
        _check(text)


def test_error_names_the_rule() -> None:
    with pytest.raises(ValueError, match="rule 'too_hot'"):
        validate_rules([AlarmRuleSpec(key="too_hot", condition="nope > 1")], CHANNELS)


def test_validate_rules_duplicate_keys_and_limit() -> None:
    dup = [
        AlarmRuleSpec(key="a", condition="count > 1"),
        AlarmRuleSpec(key="a", condition="count > 2"),
    ]
    with pytest.raises(ValueError, match="duplicate rule key: a"):
        validate_rules(dup, CHANNELS)
    many = [AlarmRuleSpec(key=f"r{i}", condition="count > 1") for i in range(51)]
    with pytest.raises(ValueError, match="at most 50"):
        validate_rules(many, CHANNELS)
    validate_rules(many[:50], CHANNELS)


def test_rule_key_pattern_and_default_severity() -> None:
    assert AlarmRuleSpec(key="a1_b", condition="count > 1").severity == "warning"
    for bad in ("", "A", "1a", "a-b", "a" * 33):
        with pytest.raises(ValueError):
            AlarmRuleSpec(key=bad, condition="count > 1")
    with pytest.raises(ValueError):
        AlarmRuleSpec(key="a", condition="count > 1", severity="fatal")  # type: ignore[arg-type]


@pytest.mark.parametrize(
    ("op", "value", "expected"),
    [
        ("<", 4, True),
        ("<", 5, False),
        ("<=", 5, True),
        ("<=", 6, False),
        (">", 6, True),
        (">", 5, False),
        (">=", 5, True),
        (">=", 4, False),
        ("==", 5, True),
        ("==", 4, False),
    ],
)
def test_matches(op: str, value: float, expected: bool) -> None:
    assert matches(ParsedCondition("c", op, 5), value) is expected  # type: ignore[arg-type]


def test_matches_booleans() -> None:
    on = ParsedCondition("door.open", "==", True)
    off = ParsedCondition("door.open", "==", False)
    assert matches(on, True) and not matches(on, False)
    assert matches(off, False) and not matches(off, True)
