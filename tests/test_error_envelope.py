"""The error envelope always serialises, whatever request text an error echoes."""

import json

from fastapi.exceptions import RequestValidationError

from sentrel.errors import AppError
from sentrel.main import _app_error, _validation_error


async def test_validation_error_with_a_lone_surrogate_in_loc_and_msg_encodes() -> None:
    exc = RequestValidationError(
        [{"type": "value_error", "loc": ("body", "params", "\ud800"), "msg": "bad \ud800"}]
    )
    response = await _validation_error(None, exc)  # type: ignore[arg-type]
    body = json.loads(response.body)  # the body is already UTF-8 bytes
    assert response.status_code == 422
    assert body["error"]["code"] == "validation_error"
    assert "\\ud800" in body["error"]["details"]["errors"][0]["msg"]


async def test_app_error_with_a_lone_surrogate_in_details_encodes() -> None:
    exc = AppError("bad_thing", "no \ud800", 400, {"field": ["x\ud800"]})
    response = await _app_error(None, exc)  # type: ignore[arg-type]
    body = json.loads(response.body)
    assert response.status_code == 400
    assert body["error"]["details"] == {"field": ["x\\ud800"]}
