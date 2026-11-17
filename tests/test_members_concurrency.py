"""The last-admin guard under concurrent requests, with real transactions (no mocks).

Each "request" is a member handler running in its own ``tenant_session``. A transaction is
held open by staying inside its ``async with`` block. Ordering comes from events and from
waiting until a backend is blocked on a lock (``pg_locks``), never from sleeps.
"""

import asyncio
from collections.abc import Awaitable, Callable
from typing import Any
from uuid import UUID

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncSession

from sentrel.db.session import tenant_session
from sentrel.errors import Conflict, NotFound
from sentrel.identity import routes_members
from sentrel.identity.models import Membership
from sentrel.identity.principal import ROLE_SCOPES, Principal
from sentrel.identity.routes_members import MemberUpdate, change_role, remove_member
from sentrel.tenancy.models import Tenant
from tests.factories import make_tenant, make_user

TIMEOUT = 10  # seconds; a safety net only, never the synchronisation mechanism


async def _member_id(conn: AsyncConnection, email: str) -> UUID:
    result = await conn.execute(
        text("select m.id from memberships m join users u on u.id = m.user_id where u.email = :e"),
        {"e": email},
    )
    return result.scalar_one()


async def _admins(conn: AsyncConnection, tenant: Tenant) -> list[str]:
    result = await conn.execute(
        text(
            "select u.email from memberships m join users u on u.id = m.user_id "
            "where m.tenant_id = :t and m.role = 'admin' order by 1"
        ),
        {"t": tenant.id},
    )
    return list(result.scalars().all())


def _principal(tenant: Tenant) -> Principal:
    return Principal(
        kind="user",
        id=tenant.id,  # any id; the handlers only need the tenant
        tenant_id=tenant.id,
        scopes=ROLE_SCOPES["admin"],
        platform_admin=False,
    )


async def _backend_pid(db: AsyncSession) -> int:
    return int((await db.execute(text("select pg_backend_pid()"))).scalar_one())


async def _wait_until_blocked_or_done(
    conn: AsyncConnection, pid: int, task: asyncio.Task[Any]
) -> bool:
    """True once backend ``pid`` waits on a lock; False if ``task`` finished without waiting."""
    async with asyncio.timeout(TIMEOUT):
        while not task.done():
            waiting = await conn.execute(
                text("select exists(select 1 from pg_locks where pid = :pid and not granted)"),
                {"pid": pid},
            )
            if waiting.scalar_one():
                return True
            await asyncio.sleep(0)  # yield to the task; the check above is the condition
    return False


async def _in_transaction(
    tenant: Tenant,
    action: Callable[[AsyncSession], Awaitable[Any]],
    pid_ready: asyncio.Future[int] | None = None,
) -> Any:
    async with tenant_session(tenant.id) as db:
        if pid_ready is not None:
            pid_ready.set_result(await _backend_pid(db))
        return await action(db)


async def test_second_demotion_waits_for_the_first_then_is_last_admin(
    owner_conn: AsyncConnection,
) -> None:
    """Admins X and Y. T1 demotes X and holds its transaction open; T2 demotes Y.

    T2 must block on T1's admin-set lock, and once T1 commits it must see X demoted and
    refuse: Y is the last admin.
    """
    acme = await make_tenant("acme")
    await make_user("x@acme.example", tenant=acme, role="admin")
    await make_user("y@acme.example", tenant=acme, role="admin")
    x = await _member_id(owner_conn, "x@acme.example")
    y = await _member_id(owner_conn, "y@acme.example")
    principal = _principal(acme)
    demote = MemberUpdate(role="viewer")

    async with tenant_session(acme.id) as t1:
        out = await change_role(x, demote, principal, t1)
        assert out.role == "viewer"

        loop = asyncio.get_running_loop()
        t2_pid: asyncio.Future[int] = loop.create_future()
        t2 = asyncio.create_task(
            _in_transaction(acme, lambda db: change_role(y, demote, principal, db), t2_pid)
        )
        async with asyncio.timeout(TIMEOUT):
            pid = await t2_pid
        assert await _wait_until_blocked_or_done(owner_conn, pid, t2), "T2 did not wait for T1"
        # T1 commits on leaving this block.

    with pytest.raises(Conflict) as refused:
        async with asyncio.timeout(TIMEOUT):
            await t2
    assert refused.value.code == "last_admin"
    assert await _admins(owner_conn, acme) == ["y@acme.example"]


async def _start(
    tenant: Tenant, action: Callable[[AsyncSession], Awaitable[Any]]
) -> tuple[asyncio.Task[Any], int]:
    """Run ``action`` in its own transaction as a task; return the task and its backend pid."""
    pid_ready: asyncio.Future[int] = asyncio.get_running_loop().create_future()
    task = asyncio.create_task(_in_transaction(tenant, action, pid_ready))
    async with asyncio.timeout(TIMEOUT):
        pid = await pid_ready
    return task, pid


@pytest.mark.parametrize("removal", ["delete", "demote"])
async def test_promotion_race_never_leaves_the_tenant_without_an_admin(
    owner_conn: AsyncConnection, monkeypatch: pytest.MonkeyPatch, removal: str
) -> None:
    """Admin X, viewer Y. Three overlapping requests:

    T3 removes Y (or demotes Y to operator) and is paused after reading Y, while Y is still
    a viewer; T1 promotes Y to admin; T2 demotes X. T3 holds the lock on the admin set and
    on Y, so T1 and T2 must both wait for it; after that they run in either order. However
    they land, nothing deadlocks, every refusal is a clean 404 or 409, and the tenant ends
    with at least one admin.
    """
    acme = await make_tenant("acme")
    await make_user("x@acme.example", tenant=acme, role="admin")
    await make_user("y@acme.example", tenant=acme, role="viewer")
    x = await _member_id(owner_conn, "x@acme.example")
    y = await _member_id(owner_conn, "y@acme.example")
    principal = _principal(acme)

    # Pause T3 straight after it has read the target membership.
    real_load = routes_members._load
    t3_loaded = asyncio.Event()
    t3_resume = asyncio.Event()

    async def paused_load(db: AsyncSession, member_id: UUID) -> tuple[Membership, Any]:
        row = await real_load(db, member_id)
        if member_id == y and not t3_loaded.is_set():
            t3_loaded.set()
            await t3_resume.wait()
        return row

    monkeypatch.setattr(routes_members, "_load", paused_load)

    async def t3_action(db: AsyncSession) -> Any:
        if removal == "delete":
            return await remove_member(y, principal, db)
        # "operator", not "viewer": the role T3 read, so the ORM would skip a no-op UPDATE.
        return await change_role(y, MemberUpdate(role="operator"), principal, db)

    tasks: list[asyncio.Task[Any]] = []
    try:
        t3 = asyncio.create_task(_in_transaction(acme, t3_action))
        tasks.append(t3)
        async with asyncio.timeout(TIMEOUT):
            await t3_loaded.wait()

        # T1: promote Y. T3 holds Y and the admin set, so T1 must wait for it.
        t1, t1_pid = await _start(
            acme, lambda db: change_role(y, MemberUpdate(role="admin"), principal, db)
        )
        tasks.append(t1)
        t1_blocked = await _wait_until_blocked_or_done(owner_conn, t1_pid, t1)

        # T2: demote X. X is in T3's locked admin set, so T2 must wait too.
        t2, t2_pid = await _start(
            acme, lambda db: change_role(x, MemberUpdate(role="viewer"), principal, db)
        )
        tasks.append(t2)
        t2_blocked = await _wait_until_blocked_or_done(owner_conn, t2_pid, t2)

        t3_resume.set()
        async with asyncio.timeout(TIMEOUT):
            results = await asyncio.gather(t3, t1, t2, return_exceptions=True)
    finally:
        t3_resume.set()
        for task in tasks:
            task.cancel()

    assert not isinstance(results[0], BaseException), repr(results[0])  # T3 always succeeds
    for result in results[1:]:
        if isinstance(result, BaseException):
            # T1 finds Y gone (404) after a delete; T2 may find X the last admin (409).
            # Anything else (a deadlock surfacing as a 500) fails here.
            assert isinstance(result, Conflict | NotFound), repr(result)
            assert result.code in {"last_admin", "not_found"}, result.code

    assert await _admins(owner_conn, acme) != [], "the tenant was left with no admin"
    assert t1_blocked, "the promotion did not wait for T3's lock"
    assert t2_blocked, "the demotion did not wait for T3's lock"
