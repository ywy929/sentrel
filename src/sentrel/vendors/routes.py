"""The vendor catalog and a tenant's vendor integrations."""

import re
from datetime import UTC, datetime
from typing import Annotated, Self
from urllib.parse import urlsplit
from uuid import UUID

from fastapi import APIRouter, Depends, Request, Response, status
from pydantic import (
    AfterValidator,
    AnyHttpUrl,
    Field,
    StringConstraints,
    TypeAdapter,
    field_validator,
    model_validator,
)
from sqlalchemy import exists, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from sentrel.devices.models import Gateway
from sentrel.errors import AppError, Conflict, NotFound, body_error
from sentrel.identity.deps import TenantDb, require
from sentrel.identity.principal import Principal
from sentrel.pagination import PageQuery, paginate
from sentrel.schemas import CamelModel, CamelPatchModel, Name, Page, StorableText, storable_text
from sentrel.vendors import credentials
from sentrel.vendors.base import REGISTRY
from sentrel.vendors.models import (
    BASE_URL_MAX_LENGTH,
    CREDENTIAL_REF_PATTERN,
    NAME_UNIQUE,
    PULL_INTERVAL_MAX,
    PULL_INTERVAL_MIN,
    VendorIntegration,
)

router = APIRouter(tags=["vendors"])

ReadHierarchy = Annotated[Principal, Depends(require("hierarchy:read"))]
ManageIntegrations = Annotated[Principal, Depends(require("integrations:manage"))]

CredentialRef = Annotated[str, StringConstraints(pattern=CREDENTIAL_REF_PATTERN)]
PullInterval = Annotated[int, Field(ge=PULL_INTERVAL_MIN, le=PULL_INTERVAL_MAX)]
_SCHEME = re.compile(r"^https?://")
_http_url: TypeAdapter[AnyHttpUrl] = TypeAdapter(AnyHttpUrl)


def _valid_base_url(value: str) -> str:
    """The URL as written (stripped), if it is a plain http(s) URL of at most 300 characters,
    with no credentials, query string or fragment (adapters append their own paths to it)."""
    value = storable_text(value.strip())
    if len(value) > BASE_URL_MAX_LENGTH:
        raise ValueError(f"must be at most {BASE_URL_MAX_LENGTH} characters")
    # Exactly the database check (base_url ~ '^https?://'), so nothing accepted here can fail it.
    if not _SCHEME.match(value) or any(c.isspace() for c in value):
        raise ValueError("must be an http or https URL without whitespace")
    try:
        parsed = _http_url.validate_python(value)
    except ValueError:
        raise ValueError("must be an http or https URL") from None
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("must not contain credentials")
    if "?" in value or "#" in value:
        raise ValueError("must not contain a query string or fragment")
    return value


IntegrationName = Annotated[Name, AfterValidator(storable_text)]


class _Capabilities(CamelModel):
    filters_by_time: bool
    pull_margin_seconds: int
    commands: bool
    events: bool


class VendorOut(CamelModel):
    slug: str
    display_name: str
    channel_keys: list[str]
    capabilities: _Capabilities


@router.get(
    "/vendors",
    response_model=list[VendorOut],
    summary="List the registered vendor adapters and their capabilities",
)
async def list_vendors(principal: ReadHierarchy) -> list[VendorOut]:
    out: list[VendorOut] = []
    for slug in sorted(REGISTRY):
        adapter = REGISTRY[slug]
        caps = adapter.capabilities()
        out.append(
            VendorOut(
                slug=slug,
                display_name=adapter.display_name,
                channel_keys=list(adapter.channel_keys),
                capabilities=_Capabilities(
                    filters_by_time=caps.filters_by_time,
                    pull_margin_seconds=caps.pull_margin_seconds,
                    commands=caps.commands,
                    events=caps.events,
                ),
            )
        )
    return out


class IntegrationCreate(CamelModel):
    vendor: Annotated[str, StringConstraints(min_length=1, max_length=64)]
    name: IntegrationName
    base_url: StorableText
    credential_ref: CredentialRef | None = None
    pull_interval_seconds: PullInterval = 300
    enabled: bool = True

    @field_validator("base_url")
    @classmethod
    def _base_url(cls, value: str) -> str:
        return _valid_base_url(value)


class IntegrationUpdate(CamelPatchModel):
    """``vendor`` is not a field: the model forbids extras, so changing it is a 422."""

    name: IntegrationName | None = None
    base_url: StorableText | None = None
    credential_ref: CredentialRef | None = None
    pull_interval_seconds: PullInterval | None = None
    enabled: bool | None = None

    @field_validator("base_url")
    @classmethod
    def _base_url(cls, value: str | None) -> str | None:
        return None if value is None else _valid_base_url(value)

    @model_validator(mode="after")
    def _not_empty(self) -> Self:
        if not self.model_fields_set:
            raise ValueError("at least one field is required")
        # Only credential_ref may be cleared (set to null).
        for field in ("name", "base_url", "pull_interval_seconds", "enabled"):
            if field in self.model_fields_set and getattr(self, field) is None:
                raise ValueError(f"{field} cannot be null")
        return self


class IntegrationOut(CamelModel):
    id: UUID
    vendor: str
    name: str
    base_url: str
    credential_ref: str | None
    credential_present: bool
    pull_interval_seconds: int
    enabled: bool
    status: str
    consecutive_auth_failures: int
    last_run_at: datetime | None
    created_at: datetime
    updated_at: datetime


def _out(row: VendorIntegration) -> IntegrationOut:
    return IntegrationOut(
        id=row.id,
        vendor=row.vendor,
        name=row.name,
        base_url=row.base_url,
        credential_ref=row.credential_ref,
        credential_present=(
            row.credential_ref is not None and credentials.resolve(row.credential_ref) is not None
        ),
        pull_interval_seconds=row.pull_interval_seconds,
        enabled=row.enabled,
        status=row.status,
        consecutive_auth_failures=row.consecutive_auth_failures,
        last_run_at=row.last_run_at,
        created_at=row.created_at,
        updated_at=row.updated_at,
    )


def _unprocessable(message: str, field: str) -> AppError:
    """The same 422 envelope request validation produces, for a check that needs the registry."""
    return body_error(field, message)


def _check_allowed_host(request: Request, base_url: str) -> None:
    """With an allow-list set (a public deploy has one), the base URL's host must be on it."""
    allowed = request.app.state.settings.vendor_allowed_hosts
    if not allowed:
        return
    host = urlsplit(base_url).hostname
    if host is None or host not in {h.lower() for h in allowed}:
        raise _unprocessable("host is not on this deployment's vendor allow-list", "baseUrl")


async def load_integration(
    db: AsyncSession, integration_id: UUID, lock: str | None = None
) -> VendorIntegration:
    """The live integration with this id in the caller's tenant, or NotFound (RLS hides others).

    ``lock="share"`` is for creating a gateway on it; ``lock="update"`` for changing or
    deleting it. The two conflict, so a gateway is never created on an integration being
    deleted.
    """
    stmt = select(VendorIntegration).where(
        VendorIntegration.id == integration_id, VendorIntegration.deleted_at.is_(None)
    )
    if lock == "share":
        stmt = stmt.with_for_update(read=True, of=VendorIntegration)
    elif lock == "update":
        stmt = stmt.with_for_update(of=VendorIntegration)
    row = (await db.scalars(stmt)).one_or_none()
    if row is None:
        raise NotFound("Integration not found")
    return row


async def _flush(db: AsyncSession) -> None:
    try:
        await db.flush()
    except IntegrityError as exc:
        if NAME_UNIQUE not in str(exc.orig):
            raise
        raise Conflict("name_taken", "That name is already in use") from None


@router.post(
    "/integrations",
    status_code=status.HTTP_201_CREATED,
    response_model=IntegrationOut,
    summary="Connect the tenant to a vendor cloud by credential reference",
)
async def create_integration(
    body: IntegrationCreate, principal: ManageIntegrations, db: TenantDb, request: Request
) -> IntegrationOut:
    assert principal.tenant_id is not None  # TenantDb has already required a tenant
    if body.vendor not in REGISTRY:
        raise _unprocessable("unknown vendor", "vendor")
    _check_allowed_host(request, body.base_url)
    row = VendorIntegration(
        tenant_id=principal.tenant_id,
        vendor=body.vendor,
        name=body.name,
        base_url=body.base_url,
        credential_ref=body.credential_ref,
        pull_interval_seconds=body.pull_interval_seconds,
        enabled=body.enabled,
    )
    db.add(row)
    await _flush(db)
    return _out(row)


@router.get(
    "/integrations",
    response_model=Page[IntegrationOut],
    summary="List the tenant's vendor integrations",
)
async def list_integrations(
    principal: ReadHierarchy, db: TenantDb, params: PageQuery
) -> Page[IntegrationOut]:
    stmt = select(VendorIntegration).where(
        VendorIntegration.tenant_id == principal.tenant_id, VendorIntegration.deleted_at.is_(None)
    )
    rows, next_cursor = await paginate(db, stmt, VendorIntegration, params)
    return Page[IntegrationOut](items=[_out(r) for r in rows], next_cursor=next_cursor)


@router.get(
    "/integrations/{integration_id}",
    response_model=IntegrationOut,
    summary="Read one vendor integration",
)
async def get_integration(
    integration_id: UUID, principal: ReadHierarchy, db: TenantDb
) -> IntegrationOut:
    return _out(await load_integration(db, integration_id))


@router.patch(
    "/integrations/{integration_id}",
    response_model=IntegrationOut,
    summary="Change an integration; also resets an auth_failed one to ok",
)
async def update_integration(
    integration_id: UUID,
    body: IntegrationUpdate,
    principal: ManageIntegrations,
    db: TenantDb,
    request: Request,
) -> IntegrationOut:
    """Any PATCH also puts a stopped (``auth_failed``) integration back to ``ok``.

    The row is read ``FOR UPDATE``: a pull's auth-failure ``UPDATE`` either commits before the
    read (and is then reset here) or waits for this commit. Unlocked, it could commit between
    the read and the flush, and an unchanged ``status`` would be left out of the ``UPDATE``.
    No gateway row is touched, so no lock cycle with a pull.
    """
    if body.base_url is not None:
        _check_allowed_host(request, body.base_url)
    row = await load_integration(db, integration_id, lock="update")
    for field in body.model_fields_set:
        setattr(row, field, getattr(body, field))
    row.status = "ok"
    row.consecutive_auth_failures = 0
    await _flush(db)
    return _out(row)


@router.delete(
    "/integrations/{integration_id}",
    status_code=status.HTTP_204_NO_CONTENT,
    summary="Delete a vendor integration",
)
async def delete_integration(
    integration_id: UUID, principal: ManageIntegrations, db: TenantDb
) -> Response:
    row = await load_integration(db, integration_id, lock="update")
    in_use = await db.scalar(
        select(exists().where(Gateway.integration_id == row.id, Gateway.deleted_at.is_(None)))
    )
    if in_use:
        raise Conflict("integration_in_use", "Gateways still pull through this integration")
    row.deleted_at = datetime.now(UTC)
    await db.flush()
    return Response(status_code=status.HTTP_204_NO_CONTENT)
