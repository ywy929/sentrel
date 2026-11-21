from typing import Any


class AppError(Exception):
    def __init__(
        self, code: str, message: str, status: int, details: dict[str, Any] | None = None
    ) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.details = details


class NotFound(AppError):
    def __init__(self, message: str = "Not found", details: dict[str, Any] | None = None) -> None:
        super().__init__("not_found", message, 404, details)


class Conflict(AppError):
    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(code, message, 409, details)


UNAUTHENTICATED_MESSAGE = "Authentication required"


class Unauthenticated(AppError):
    """Every 401 carries this one code and message, whatever check failed."""

    def __init__(self) -> None:
        super().__init__("unauthenticated", UNAUTHENTICATED_MESSAGE, 401)


class Forbidden(AppError):
    def __init__(self, message: str = "Forbidden", details: dict[str, Any] | None = None) -> None:
        super().__init__("forbidden", message, 403, details)


class ServiceUnavailable(AppError):
    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(code, message, 503, details)


class BadRequest(AppError):
    def __init__(self, code: str, message: str, details: dict[str, Any] | None = None) -> None:
        super().__init__(code, message, 400, details)


VALIDATION_MESSAGE = "Request validation failed"


class ValidationFailed(AppError):
    """The 422 envelope request validation produces, for a check a route makes itself."""

    def __init__(self, errors: list[dict[str, Any]]) -> None:
        super().__init__("validation_error", VALIDATION_MESSAGE, 422, {"errors": errors})


def body_error(field: str, message: str) -> ValidationFailed:
    """A 422 for one body field, shaped like request validation's own errors."""
    return ValidationFailed([{"type": "value_error", "loc": ["body", field], "msg": message}])
