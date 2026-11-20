"""The alarm rule grammar: ``<channel key> <op> <value>``. Pure; no database, no web framework.

``number`` and ``integer`` channels take ``< <= > >=`` with a decimal literal; ``==`` only on
``integer`` channels with an integer literal. ``boolean`` channels take ``== true`` or
``== false`` and nothing else. ``string`` channels take no rules.
"""

import math
import re
from collections import Counter
from dataclasses import dataclass
from typing import Annotated, Literal, cast

from pydantic import Field

from sentrel.catalogue.spec import ChannelSpec
from sentrel.schemas import CamelModel, StorableText

Severity = Literal["critical", "major", "minor", "warning"]
Operator = Literal["<", "<=", ">", ">=", "=="]

RULE_KEY_PATTERN = r"^[a-z][a-z0-9_]{0,31}$"
MAX_RULES = 50
MAX_CONDITION_LENGTH = 200

# re.ASCII: ``\d`` and ``\s`` match ASCII digits and whitespace only.
_CONDITION = re.compile(r"^\s*([A-Za-z0-9_.]+)\s*(<=|>=|==|<|>)\s*(\S+)\s*$", re.ASCII)
_INTEGER = re.compile(r"-?\d+", re.ASCII)
_DECIMAL = re.compile(r"-?\d+(\.\d+)?", re.ASCII)


class AlarmRuleSpec(CamelModel):
    key: Annotated[str, Field(pattern=RULE_KEY_PATTERN)]
    condition: Annotated[StorableText, Field(max_length=MAX_CONDITION_LENGTH)]
    severity: Severity = "warning"


@dataclass(frozen=True)
class ParsedCondition:
    channel: str
    op: Operator
    value: float | int | bool


def parse_condition(text: str) -> ParsedCondition:
    """Parse a condition; ``ValueError`` if it is not in the grammar.

    The channel's type is not known here, so this refuses only what is wrong whatever the
    channel is; ``validate_rules`` checks the operator and literal against the channel.
    Messages never echo the literal (it may not even be encodable).
    """
    if not text.isascii():
        raise ValueError("a condition must be ASCII text")
    found = _CONDITION.match(text)
    if found is None:
        raise ValueError("expected '<channel> <op> <value>' with op one of < <= > >= ==")
    channel, op, literal = found.groups()
    value: float | int | bool
    if literal in ("true", "false"):
        if op != "==":
            raise ValueError("a boolean condition must use ==")
        value = literal == "true"
    elif _INTEGER.fullmatch(literal):
        value = int(literal)
    elif _DECIMAL.fullmatch(literal):
        if op == "==":
            raise ValueError("== takes an integer literal")
        value = float(literal)
        if not math.isfinite(value):
            raise ValueError("the number is too large")
    else:
        raise ValueError("the value is not a decimal number, true or false")
    return ParsedCondition(channel, cast(Operator, op), value)


def _check_against_channel(parsed: ParsedCondition, channel: ChannelSpec) -> None:
    kind = channel.data_type
    if kind == "string":
        raise ValueError(f"channel '{channel.key}' is a string channel and takes no rules")
    if kind == "boolean":
        if parsed.op != "==" or not isinstance(parsed.value, bool):
            raise ValueError(f"boolean channel '{channel.key}' takes only == true or == false")
        return
    if isinstance(parsed.value, bool):
        raise ValueError(f"channel '{channel.key}' is numeric and cannot be compared to a boolean")
    if parsed.op == "==" and kind != "integer":
        raise ValueError("== is allowed only on integer channels")


def validate_rules(rules: list[AlarmRuleSpec], channels: list[ChannelSpec]) -> None:
    """Check ``rules`` against the type's ``channels``; ``ValueError`` naming the rule."""
    if len(rules) > MAX_RULES:
        raise ValueError(f"at most {MAX_RULES} rules per device type")
    duplicates = sorted(key for key, n in Counter(r.key for r in rules).items() if n > 1)
    if duplicates:
        raise ValueError(f"duplicate rule key: {', '.join(duplicates)}")
    by_key = {c.key: c for c in channels}
    for rule in rules:
        try:
            parsed = parse_condition(rule.condition)
            channel = by_key.get(parsed.channel)
            if channel is None:
                raise ValueError(f"channel '{parsed.channel}' is not declared on this type")
            _check_against_channel(parsed, channel)
        except ValueError as exc:
            raise ValueError(f"rule '{rule.key}': {exc}") from None


def matches(parsed: ParsedCondition, value: float | int | bool) -> bool:
    """Whether ``value`` satisfies the condition."""
    match parsed.op:
        case "<":
            return value < parsed.value
        case "<=":
            return value <= parsed.value
        case ">":
            return value > parsed.value
        case ">=":
            return value >= parsed.value
        case "==":
            return value == parsed.value
