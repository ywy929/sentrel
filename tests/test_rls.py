"""Row-level security: no tenant context means zero rows and no writes."""

import uuid

import httpx
import pytest
from sqlalchemy import func, insert, select, text, update
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession, create_async_engine

from sentrel.db import engine as db_engine
from sentrel.db.session import system_session, tenant_session
from sentrel.settings import Settings
from sentrel.tenancy.models import Tenant
from tests.factories import make_tenant


async def _count_tenants(conn: AsyncConnection, slug: str | None = None) -> int:
    stmt = select(func.count()).select_from(Tenant)
    if slug is not None:
        stmt = stmt.where(Tenant.slug == slug)
    return (await conn.execute(stmt)).scalar_one()


async def test_session_without_context_sees_nothing(
    app_engine: AsyncEngine, owner_conn: AsyncConnection
) -> None:
    await make_tenant("acme")
    assert await _count_tenants(owner_conn) == 1
    async with AsyncSession(app_engine) as s:  # no set_config at all
        assert (await s.execute(select(func.count()).select_from(Tenant))).scalar_one() == 0


async def test_session_without_context_cannot_insert(
    app_engine: AsyncEngine, owner_conn: AsyncConnection
) -> None:
    async with AsyncSession(app_engine) as s:
        s.add(Tenant(slug="ghost", name="Ghost"))
        with pytest.raises(DBAPIError, match="row-level security"):
            await s.commit()
    assert await _count_tenants(owner_conn) == 0


async def test_session_without_context_cannot_update_or_delete(
    app_engine: AsyncEngine, owner_conn: AsyncConnection
) -> None:
    a = await make_tenant("acme")
    async with AsyncSession(app_engine) as s, s.begin():
        upd = await s.execute(update(Tenant).where(Tenant.id == a.id).values(name="x"))
        dele = await s.execute(text("delete from tenants"))
        assert upd.rowcount == 0 and dele.rowcount == 0  # type: ignore[attr-defined]
    assert await _count_tenants(owner_conn) == 1


async def test_unknown_scope_sees_nothing(app_engine: AsyncEngine) -> None:
    a = await make_tenant("acme")
    async with AsyncSession(app_engine) as s, s.begin():
        await s.execute(
            text(
                "select set_config('app.scope','admin',true), set_config('app.tenant_id',:t,true)"
            ),
            {"t": str(a.id)},
        )
        assert (await s.execute(select(func.count()).select_from(Tenant))).scalar_one() == 0


async def test_tenant_scope_without_tenant_id_sees_nothing(app_engine: AsyncEngine) -> None:
    await make_tenant("acme")
    async with AsyncSession(app_engine) as s, s.begin():
        await s.execute(text("select set_config('app.scope','tenant',true)"))
        assert (await s.execute(select(func.count()).select_from(Tenant))).scalar_one() == 0


async def test_tenant_session_sees_only_its_tenant() -> None:
    a, _b = await make_tenant("acme"), await make_tenant("borealis")
    async with tenant_session(a.id) as s:
        assert [t.slug for t in (await s.scalars(select(Tenant))).all()] == ["acme"]


async def test_tenant_session_cannot_update_other_tenant(owner_conn: AsyncConnection) -> None:
    a, b = await make_tenant("acme"), await make_tenant("borealis")
    async with tenant_session(a.id) as s:
        res = await s.execute(update(Tenant).where(Tenant.id == b.id).values(name="x"))
        assert res.rowcount == 0  # type: ignore[attr-defined]
    name = (await owner_conn.execute(select(Tenant.name).where(Tenant.id == b.id))).scalar_one()
    assert name == "Borealis"


async def test_tenant_session_cannot_insert_for_other_tenant() -> None:
    a = await make_tenant("acme")
    with pytest.raises(DBAPIError, match="row-level security"):
        async with tenant_session(a.id) as s:
            await s.execute(insert(Tenant).values(id=uuid.uuid4(), slug="intruder", name="I"))


async def test_tenant_session_commits_on_exit_and_rolls_back_on_error(
    owner_conn: AsyncConnection,
) -> None:
    a = await make_tenant("acme")
    async with tenant_session(a.id) as s:
        await s.execute(update(Tenant).where(Tenant.id == a.id).values(name="Committed"))
    with pytest.raises(RuntimeError):
        async with tenant_session(a.id) as s:
            await s.execute(update(Tenant).where(Tenant.id == a.id).values(name="Rolled back"))
            raise RuntimeError("boom")
    name = (await owner_conn.execute(select(Tenant.name).where(Tenant.id == a.id))).scalar_one()
    assert name == "Committed"


async def test_system_session_sees_everything() -> None:
    await make_tenant("acme")
    await make_tenant("borealis")
    async with system_session() as s:
        assert (await s.execute(select(func.count()).select_from(Tenant))).scalar_one() == 2


async def test_context_does_not_leak_between_transactions(test_settings: Settings) -> None:
    """A pooled engine with exactly one connection: the second transaction reuses the
    connection the tenant transaction used, and must see nothing."""
    a = await make_tenant("acme")
    pooled = create_async_engine(test_settings.database_url, pool_size=1, max_overflow=0)
    db_engine.configure(test_settings.database_url, pooled)
    try:
        async with tenant_session(a.id) as s:
            pid = (await s.execute(text("select pg_backend_pid()"))).scalar_one()
            assert (await s.execute(select(func.count()).select_from(Tenant))).scalar_one() == 1
        async with AsyncSession(pooled) as s:  # same pool, new transaction
            assert (await s.execute(text("select pg_backend_pid()"))).scalar_one() == pid
            assert (await s.execute(select(func.count()).select_from(Tenant))).scalar_one() == 0
            scope = (await s.execute(text("select current_setting('app.scope', true)"))).scalar()
            assert scope in (None, "")
    finally:
        await pooled.dispose()


async def test_app_role_cannot_bypass(app_engine: AsyncEngine) -> None:
    async with AsyncSession(app_engine) as s:
        row = (
            await s.execute(
                text("select rolbypassrls, rolsuper from pg_roles where rolname = current_user")
            )
        ).one()
        assert tuple(row) == (False, False)


async def test_app_role_cannot_touch_alembic_version(app_engine: AsyncEngine) -> None:
    async with AsyncSession(app_engine) as s:
        with pytest.raises(DBAPIError, match="permission denied"):
            await s.execute(text("select * from alembic_version"))


async def test_tenants_table_forces_rls(owner_conn: AsyncConnection) -> None:
    row = (
        await owner_conn.execute(
            text("select relrowsecurity, relforcerowsecurity from pg_class where relname='tenants'")
        )
    ).one()
    assert tuple(row) == (True, True)


async def test_updated_at_moves_on_raw_sql_update(owner_conn: AsyncConnection) -> None:
    a = await make_tenant("acme")
    before = (await owner_conn.execute(text("select created_at, updated_at from tenants"))).one()
    assert before.created_at.tzinfo is not None
    await owner_conn.execute(
        text("update tenants set name = 'Renamed' where id = :id"), {"id": a.id}
    )
    after = (await owner_conn.execute(text("select created_at, updated_at from tenants"))).one()
    assert after.updated_at > before.updated_at
    assert after.created_at == before.created_at


async def test_slug_unique_among_live_rows_only(owner_conn: AsyncConnection) -> None:
    a = await make_tenant("acme")
    with pytest.raises(IntegrityError):
        await make_tenant("acme")
    await owner_conn.execute(
        text("update tenants set deleted_at = now() where id = :id"), {"id": a.id}
    )
    await make_tenant("acme")  # the slug is free again once the old row is soft-deleted
    assert await _count_tenants(owner_conn, "acme") == 2


async def test_request_transaction_rolls_back_on_error(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    r = await client.post("/_test/tenants/acme/boom")
    assert r.status_code == 500
    assert r.json()["error"]["code"] == "internal_error"
    assert await _count_tenants(owner_conn, "acme") == 0


async def test_request_transaction_commits_on_success(
    client: httpx.AsyncClient, owner_conn: AsyncConnection
) -> None:
    r = await client.post("/_test/tenants/acme")
    assert r.status_code == 200
    assert await _count_tenants(owner_conn, "acme") == 1
