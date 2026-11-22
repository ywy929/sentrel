"""Who is making a request, and what they may do."""

from dataclasses import dataclass
from typing import Literal
from uuid import UUID

from sentrel.identity.models import Role

_READ = frozenset({"alarms:read", "hierarchy:read", "telemetry:read"})

ROLE_SCOPES: dict[Role, frozenset[str]] = {
    "viewer": _READ,
    "operator": _READ | {"alarms:write", "commands:write"},
    "admin": frozenset(
        {
            "alarms:read",
            "alarms:write",
            "commands:write",
            "control:arm",
            "hierarchy:read",
            "hierarchy:write",
            "integrations:manage",
            "members:manage",
            "principals:manage",
            "schedules:write",
            "telemetry:read",
        }
    ),
}

# Scopes a service key may hold. Later phases extend this set.
SERVICE_SCOPES = frozenset(
    {
        "alarms:read",
        "blobs:write",
        "commands:write",
        "events:write",
        "hierarchy:read",
        "hierarchy:write",
        "mcp:use",
        "telemetry:read",
        "telemetry:write",
    }
)

# Granted to every platform admin, in addition to any tenant scopes.
PLATFORM_SCOPE = "tenants:manage"


@dataclass(frozen=True)
class Principal:
    kind: Literal["user", "service"]
    id: UUID
    tenant_id: UUID | None
    scopes: frozenset[str]
    platform_admin: bool
