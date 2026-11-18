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
