"""Who is making a request, and what they may do."""

from dataclasses import dataclass
from typing import Literal
from uuid import UUID

_READ = frozenset({"hierarchy:read"})

ROLE_SCOPES: dict[str, frozenset[str]] = {
    "viewer": _READ,
    "operator": _READ,
    "admin": frozenset(
        {"hierarchy:read", "hierarchy:write", "members:manage", "principals:manage"}
    ),
}

# Scopes a service key may hold. Later phases extend this set.
SERVICE_SCOPES = frozenset({"hierarchy:read", "hierarchy:write"})

# Granted to every platform admin, in addition to any tenant scopes.
PLATFORM_SCOPE = "tenants:manage"


@dataclass(frozen=True)
class Principal:
    kind: Literal["user", "service"]
    id: UUID
    tenant_id: UUID | None
    scopes: frozenset[str]
    platform_admin: bool
