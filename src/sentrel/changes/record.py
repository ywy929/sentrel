"""Writing change rows: in the caller's session and transaction, one per field that changed."""

from typing import Any
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncSession

from sentrel.changes.models import Change
from sentrel.identity.principal import Principal


def _json(value: Any) -> Any:
    """A value as it is stored and read back: ids as strings, numbers as they are."""
    if isinstance(value, UUID):
        return str(value)
    if isinstance(value, dict):
        return {k: _json(v) for k, v in value.items()}
    return value


def record(
    db: AsyncSession,
    principal: Principal,
    *,
    entity: str,
    entity_id: UUID,
    site_id: UUID | None,
    field: str,
    before: Any,
    after: Any,
    note: str | None = None,
    always: bool = False,
) -> bool:
    """Add a change row unless the value is unchanged (or ``always``); returns whether it did."""
    before, after = _json(before), _json(after)
    if before == after and not always:
        return False
    if principal.tenant_id is None:  # every write route acts inside a tenant
        raise RuntimeError("a change needs a tenant")
    db.add(
        Change(
            tenant_id=principal.tenant_id,
            entity=entity,
            entity_id=entity_id,
            site_id=site_id,
            field=field,
            before=before,
            after=after,
            note=note,
            actor_id=principal.id,
            actor_kind=principal.kind,
        )
    )
    return True
