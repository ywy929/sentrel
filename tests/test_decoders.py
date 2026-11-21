import json
from datetime import UTC, datetime

import pytest

from sentrel.telemetry.decoders import DECODERS, DecodeError, encode_coldroom_v1

RECEIVED = datetime(2026, 5, 1, 12, 0, tzinfo=UTC)


def _j(obj: object) -> bytes:
    return json.dumps(obj).encode()


def test_passthrough_samples_shape() -> None:
    body = {
        "samples": [
            {"ts": "2026-05-01T11:00:00Z", "readings": {"air.temperature": 4}},
            {"ts": "2026-05-01T11:05:00Z", "readings": {"door.open": True}},
        ]
    }
    out = DECODERS["passthrough"].decode(_j(body), RECEIVED).samples
    assert [s.ts for s in out] == [
        datetime(2026, 5, 1, 11, 0, tzinfo=UTC),
        datetime(2026, 5, 1, 11, 5, tzinfo=UTC),
    ]
    assert out[0].readings == {"air.temperature": 4}
    assert out[1].readings == {"door.open": True}


def test_passthrough_single_sample_defaults_ts() -> None:
    out = DECODERS["passthrough"].decode(_j({"readings": {"air.temperature": 4}}), RECEIVED).samples
    assert len(out) == 1
    assert out[0].ts == RECEIVED
    assert out[0].readings == {"air.temperature": 4}


def test_passthrough_single_sample_with_ts() -> None:
    body = {"readings": {"a": 1}, "ts": "2026-05-01T10:00:00+00:00"}
    out = DECODERS["passthrough"].decode(_j(body), RECEIVED).samples
    assert out[0].ts == datetime(2026, 5, 1, 10, 0, tzinfo=UTC)


@pytest.mark.parametrize(
    "payload",
    [
        b"",
        b"\xff\xfe",
        b"[1]",
        b'"x"',
        b"{}",
        _j({"readings": {"a": 1}, "ts": "2026-05-01T10:00:00"}),
        _j({"readings": {}}),
        _j({"samples": [{"ts": "2026-05-01T10:00:00Z", "readings": {"a": 1}}] * 101}),
        _j({"readings": {"k" * 66: 1}}),
        b'{"readings":{"a":' + b"[" * 30000 + b"]" * 30000 + b"}}",
    ],
    ids=[
        "empty",
        "bad-utf8",
        "array",
        "string",
        "empty-object",
        "naive-ts",
        "empty-readings",
        "101-samples",
        "long-key",
        "deeply-nested",
    ],
)
def test_passthrough_rejects(payload: bytes) -> None:
    with pytest.raises(DecodeError) as exc:
        DECODERS["passthrough"].decode(payload, RECEIVED)
    assert len(str(exc.value)) <= 200


def test_passthrough_error_does_not_echo_payload() -> None:
    with pytest.raises(DecodeError) as exc:
        DECODERS["passthrough"].decode(_j({"readings": {}, "secret": "hunter2"}), RECEIVED)
    assert "hunter2" not in str(exc.value)


def test_coldroom_v1_golden() -> None:
    out = DECODERS["coldroom_v1"].decode(bytes.fromhex("010108FC026C"), RECEIVED).samples
    assert len(out) == 1
    assert out[0].ts == RECEIVED
    assert out[0].readings == {"door.open": True, "air.temperature": 23.0, "air.humidity": 62.0}


def test_coldroom_v1_negative_temperature() -> None:
    out = DECODERS["coldroom_v1"].decode(bytes.fromhex("0100FE0C026C"), RECEIVED).samples
    assert out[0].readings["air.temperature"] == -5.0


def test_coldroom_v1_ignores_other_flag_bits() -> None:
    out = DECODERS["coldroom_v1"].decode(bytes.fromhex("01FE08FC026C"), RECEIVED).samples
    assert out[0].readings["door.open"] is False


def test_coldroom_v1_fault_sentinel_omits_temperature() -> None:
    out = DECODERS["coldroom_v1"].decode(bytes.fromhex("01018000026C"), RECEIVED).samples
    assert out[0].readings == {"door.open": True, "air.humidity": 62.0}


@pytest.mark.parametrize(
    "payload",
    [b"", bytes(5), bytes(7), bytes.fromhex("020108FC026C")],
    ids=["len0", "len5", "len7", "version2"],
)
def test_coldroom_v1_rejects(payload: bytes) -> None:
    with pytest.raises(DecodeError):
        DECODERS["coldroom_v1"].decode(payload, RECEIVED)


@pytest.mark.parametrize("temperature", [23.0, -5.0, 0.0, -0.01, 327.67, None])
def test_coldroom_v1_round_trip(temperature: float | None) -> None:
    raw = encode_coldroom_v1(temperature=temperature, humidity=62.3, door_open=True)
    assert len(raw) == 6
    readings = DECODERS["coldroom_v1"].decode(raw, RECEIVED).samples[0].readings
    if temperature is None:
        assert "air.temperature" not in readings
    else:
        assert readings["air.temperature"] == pytest.approx(temperature, abs=0.01)
    assert readings["air.humidity"] == pytest.approx(62.3, abs=0.1)
    assert readings["door.open"] is True


EVENT_TS = "2026-05-01T11:00:00+00:00"


def test_json_decoder_events_only_and_mixed() -> None:
    body = {"type": "door", "ts": EVENT_TS, "body": {"n": 1.0, "open": True}}
    only = DECODERS["passthrough"].decode(_j({"events": [body]}), RECEIVED)
    assert only.samples == []
    assert only.dropped_events == 0
    (event,) = only.events
    assert (event.type, event.ts) == ("door", datetime(2026, 5, 1, 11, 0, tzinfo=UTC))
    assert event.body == {"n": 1.0, "open": True}
    assert repr(event.body["n"]) == "1.0"  # the number spelling survives

    mixed = DECODERS["passthrough"].decode(
        _j({"readings": {"air.temperature": 4}, "events": [body]}), RECEIVED
    )
    assert [s.readings for s in mixed.samples] == [{"air.temperature": 4}]
    assert len(mixed.events) == 1


@pytest.mark.parametrize(
    "bad",
    [
        {"ts": EVENT_TS, "body": {}},
        {"type": 7, "ts": EVENT_TS, "body": {}},
        {"type": "door", "ts": "2026-05-01T11:00:00", "body": {}},
        {"type": "door", "ts": "yesterday", "body": {}},
        {"type": "door", "body": {}},
        {"type": "door", "ts": EVENT_TS, "body": [1]},
        {"type": "door", "ts": EVENT_TS},
        "door",
    ],
)
def test_decoder_malformed_event_dropped_rest_lands(bad: object) -> None:
    good = {"type": "door", "ts": EVENT_TS, "body": {"n": 1}}
    out = DECODERS["passthrough"].decode(
        _j({"readings": {"air.temperature": 4}, "events": [bad, good]}), RECEIVED
    )
    assert len(out.samples) == 1
    assert [e.body for e in out.events] == [{"n": 1}]
    assert out.dropped_events == 1


def test_events_must_be_a_list_and_empty_payload_is_still_an_error() -> None:
    with pytest.raises(DecodeError):
        DECODERS["passthrough"].decode(_j({"events": {"type": "door"}}), RECEIVED)
    with pytest.raises(DecodeError):
        DECODERS["passthrough"].decode(_j({"other": 1}), RECEIVED)
