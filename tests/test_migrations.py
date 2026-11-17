"""Migrations: reversible, and a downgrade-then-upgrade lands on the identical schema."""

import asyncio
from collections.abc import Iterator
from typing import Any

import pytest
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from sentrel.identity.models import Membership
from tests.conftest import OWNER, Database, alembic_config

FRESH_DB = "sentrel_migrations"

SNAPSHOT_QUERIES: dict[str, str] = {
    "tables": """
        select c.relname, c.relrowsecurity, c.relforcerowsecurity
        from pg_class c join pg_namespace n on n.oid = c.relnamespace
        where n.nspname = 'public' and c.relkind = 'r' order by 1""",
    "columns": """
        select table_name, column_name, data_type, is_nullable, column_default
        from information_schema.columns where table_schema = 'public' order by 1, 2""",
    "indexes": """
        select tablename, indexname, indexdef from pg_indexes
        where schemaname = 'public' order by 1, 2""",
    "constraints": """
        select conrelid::regclass::text, conname, pg_get_constraintdef(oid) from pg_constraint
        where connamespace = 'public'::regnamespace order by 1, 2""",
    "policies": """
        select tablename, policyname, permissive, roles::text, cmd, qual, with_check
        from pg_policies where schemaname = 'public' order by 1, 2""",
    "triggers": """
        select tgrelid::regclass::text, tgname, pg_get_triggerdef(oid) from pg_trigger
        where not tgisinternal order by 1, 2""",
    "grants": """
        select table_name, grantee, privilege_type from information_schema.role_table_grants
        where table_schema = 'public' order by 1, 2, 3""",
}


def _snapshot(url: str) -> dict[str, list[tuple[Any, ...]]]:
    async def run() -> dict[str, list[tuple[Any, ...]]]:
        engine = create_async_engine(url, poolclass=NullPool)
        try:
            async with engine.connect() as conn:
                return {
                    name: [tuple(r) for r in (await conn.execute(text(q))).all()]
                    for name, q in SNAPSHOT_QUERIES.items()
                }
        finally:
            await engine.dispose()

    return asyncio.run(run())


def _current_revision(url: str) -> str | None:
    async def run() -> str | None:
        engine = create_async_engine(url, poolclass=NullPool)
        try:
            async with engine.connect() as conn:
                return (
                    await conn.execute(text("select version_num from alembic_version"))
                ).scalar()
        finally:
            await engine.dispose()

    return asyncio.run(run())


@pytest.fixture
def alembic_cfg_fresh_db(database: Database) -> Iterator[tuple[Config, str]]:
    database.psql(
        f"drop database if exists {FRESH_DB};\n"
        f"create database {FRESH_DB} owner sentrel_owner;\n"
        f"grant connect on database {FRESH_DB} to sentrel_app;"
    )
    url = database.url(OWNER, FRESH_DB)
    yield alembic_config(url), url
    database.psql(f"drop database if exists {FRESH_DB} with (force);")


def test_upgrade_downgrade_upgrade(alembic_cfg_fresh_db: tuple[Config, str]) -> None:
    cfg, url = alembic_cfg_fresh_db
    command.upgrade(cfg, "head")
    first = _snapshot(url)
    assert first["tables"], "upgrade created no tables"
    assert first["policies"], "upgrade created no policies"

    command.downgrade(cfg, "base")
    emptied = _snapshot(url)
    assert [t[0] for t in emptied["tables"]] == ["alembic_version"]
    assert emptied["policies"] == [] and emptied["triggers"] == []

    command.upgrade(cfg, "head")
    assert _snapshot(url) == first


def test_migrated_database_is_at_head(database: Database) -> None:
    cfg = alembic_config(database.url(OWNER))
    head = ScriptDirectory.from_config(cfg).get_current_head()
    assert head is not None
    assert _current_revision(database.url(OWNER)) == head


def test_memberships_user_id_is_indexed_in_database_and_metadata(database: Database) -> None:
    indexes = _snapshot(database.url(OWNER))["indexes"]
    found = [row for row in indexes if row[1] == "ix_memberships_user_id"]
    assert found, "ix_memberships_user_id missing from the database"
    assert found[0][0] == "memberships"
    assert found[0][2].endswith("USING btree (user_id)")
    declared = {ix.name: [c.name for c in ix.columns] for ix in Membership.__table__.indexes}
    assert declared.get("ix_memberships_user_id") == ["user_id"]
