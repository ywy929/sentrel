"""The route EMQX calls to authenticate every MQTT connection.

The lookup runs in ``system_session()``: the connecting client has no tenant yet, the
gateway's tenant is exactly what this route finds out.

Every outcome decided by the credentials is ``200`` with ``allow`` or ``deny``; only a bad
caller secret is ``401``.
"""

import hmac
from typing import Literal
from uuid import UUID

from fastapi import APIRouter, Depends, Request
from pydantic import BaseModel

from sentrel.broker.credentials import secret_matches
from sentrel.broker.gateways import find_live_broker_gateway
from sentrel.broker.topics import (
    COMMANDER_CLIENT_PREFIX,
    COMMANDER_USERNAME,
    FORWARDER_CLIENT_PREFIX,
    FORWARDER_USERNAME,
)
from sentrel.db.session import system_session
from sentrel.internal.auth import require_caller
from sentrel.settings import Settings

router = APIRouter(
    prefix="/internal/broker",
    include_in_schema=False,
    dependencies=[Depends(require_caller("broker"))],
)


class AuthRequest(BaseModel):
    username: str
    password: str
    clientid: str


class AuthResponse(BaseModel):
    result: Literal["allow", "deny"]
    is_superuser: bool = False


def _forwarder_allowed(body: AuthRequest, settings: Settings) -> bool:
    secret_ok = hmac.compare_digest(
        body.password.encode("utf-8"), settings.forwarder_secret.encode("utf-8")
    )
    return body.clientid.startswith(FORWARDER_CLIENT_PREFIX) and secret_ok


def _commander_allowed(body: AuthRequest, settings: Settings) -> bool:
    secret_ok = hmac.compare_digest(
        body.password.encode("utf-8"), settings.commander_secret.encode("utf-8")
    )
    return body.clientid.startswith(COMMANDER_CLIENT_PREFIX) and secret_ok


async def _gateway_allowed(body: AuthRequest) -> bool:
    try:
        gateway_id = UUID(body.username)
    except ValueError:
        return False
    async with system_session() as db:
        gateway = await find_live_broker_gateway(db, gateway_id)
    found = gateway is not None
    matched = secret_matches(body.password, gateway.broker_secret_hash if gateway else None)
    return found and matched and body.clientid == body.username and str(gateway_id) == body.username


@router.post("/authenticate", response_model=AuthResponse)
async def authenticate(body: AuthRequest, request: Request) -> AuthResponse:
    if body.username == FORWARDER_USERNAME:
        allowed = _forwarder_allowed(body, request.app.state.settings)
    elif body.username == COMMANDER_USERNAME:
        allowed = _commander_allowed(body, request.app.state.settings)
    else:
        allowed = await _gateway_allowed(body)
    return AuthResponse(result="allow" if allowed else "deny")
