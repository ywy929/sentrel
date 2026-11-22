"""Authentication of the platform's own processes calling ``/internal`` routes.

Each caller has its own secret, sent as ``Authorization: Bearer <secret>`` in every
environment. A missing or wrong secret is the one standard ``401``.
"""

import hmac
from collections.abc import Awaitable, Callable
from typing import Literal

from fastapi import Request

from sentrel.errors import Unauthenticated
from sentrel.identity.deps import bearer_credential
from sentrel.logging_json import note_principal
from sentrel.settings import Settings

Caller = Literal["forwarder", "broker", "scheduler"]


def _secret_for(settings: Settings, caller: Caller) -> str:
    if caller == "forwarder":
        return settings.forwarder_secret
    if caller == "broker":
        return settings.broker_auth_secret
    return settings.scheduler_secret


def require_caller(caller: Caller) -> Callable[[Request], Awaitable[None]]:
    """A dependency that passes only when the bearer is ``caller``'s secret."""

    async def dependency(request: Request) -> None:
        credential = bearer_credential(request)
        settings: Settings = request.app.state.settings
        expected = _secret_for(settings, caller)
        if not hmac.compare_digest(credential.encode("utf-8"), expected.encode("utf-8")):
            raise Unauthenticated()
        note_principal("internal", caller)

    return dependency
