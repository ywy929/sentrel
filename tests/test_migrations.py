"""Migrations: reversible, and a downgrade-then-upgrade lands on the identical schema."""

import ast
import asyncio
import re
import uuid
from pathlib import Path
from typing import Any

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.config import Config
from alembic.migration import MigrationContext
from alembic.script import ScriptDirectory
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine
from sqlalchemy.pool import NullPool

from sentrel.db.base import Base
from sentrel.identity.models import Membership
from tests.conftest import OWNER, Database, alembic_config

SNAPSHOT_QUERIES: dict[str, str] = {
    "tables": """
        select c.relname, c.relkind::text, c.relrowsecurity, c.relforcerowsecurity
        from pg_class c join pg_namespace n on n.oid = c.relnamespace
        where n.nspname = 'public' and c.relkind in ('r', 'p') order by 1""",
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
    "functions": """
        select p.proname, pg_get_function_identity_arguments(p.oid), p.prosecdef,
            p.proconfig::text, p.proacl::text
        from pg_proc p where p.pronamespace = 'public'::regnamespace order by 1, 2""",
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


def _run(url: str, *statements: str) -> None:
    async def run() -> None:
        engine = create_async_engine(url, poolclass=NullPool)
        try:
            async with engine.begin() as conn:
                await conn.execute(text("select set_config('app.scope', 'system', true)"))
                for statement in statements:
                    await conn.execute(text(statement))
        finally:
            await engine.dispose()

    asyncio.run(run())


def test_0014_refuses_a_vendor_cloud_gateway_even_deleted(
    alembic_cfg_fresh_db: tuple[Config, str],
) -> None:
    cfg, url = alembic_cfg_fresh_db
    command.upgrade(cfg, "0013")
    tenant, site, gateway = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    _run(
        url,
        f"insert into tenants (id, slug, name) values ('{tenant}', 't', 'T')",
        f"insert into sites (id, tenant_id, slug, name, timezone)"
        f" values ('{site}', '{tenant}', 's', 'S', 'UTC')",
        f"insert into gateways (id, tenant_id, site_id, kind, transport, name, deleted_at)"
        f" values ('{gateway}', '{tenant}', '{site}', 'vendor_cloud', 'vendor_api', 'G', now())",
    )
    with pytest.raises(RuntimeError, match="1 vendor_cloud gateway"):
        command.upgrade(cfg, "0014")
    assert _current_revision(url) == "0013"
    _run(url, f"delete from gateways where id = '{gateway}'")
    command.upgrade(cfg, "head")


def test_gateways_are_indexed_by_integration(database: Database) -> None:
    indexes = {row[1]: row[2] for row in _snapshot(database.url(OWNER))["indexes"]}
    assert indexes["ix_gateways_integration_id"].endswith(
        "USING btree (integration_id) WHERE (integration_id IS NOT NULL)"
    )


def test_migration_locks_existing_sites(alembic_cfg_fresh_db: tuple[Config, str]) -> None:
    cfg, url = alembic_cfg_fresh_db
    command.upgrade(cfg, "0015")
    tenant, site = uuid.uuid4(), uuid.uuid4()
    _run(
        url,
        f"insert into tenants (id, slug, name) values ('{tenant}', 't', 'T')",
        f"insert into sites (id, tenant_id, slug, name, timezone)"
        f" values ('{site}', '{tenant}', 's', 'S', 'UTC')",
    )
    command.upgrade(cfg, "0016")

    async def read() -> bool:
        engine = create_async_engine(url, poolclass=NullPool)
        try:
            async with engine.begin() as conn:
                await conn.execute(text("select set_config('app.scope', 'system', true)"))
                return bool(
                    (
                        await conn.execute(
                            text("select write_locked from sites where id = :i"), {"i": site}
                        )
                    ).scalar_one()
                )
        finally:
            await engine.dispose()

    assert asyncio.run(read()) is True


def test_site_write_lock_events_table(database: Database) -> None:
    snapshot = _snapshot(database.url(OWNER))
    assert ("site_write_lock_events", "r", True, True) in snapshot["tables"]
    columns = {(r[0], r[1]): r for r in snapshot["columns"]}
    assert columns[("sites", "write_locked")][3] == "NO"
    assert columns[("sites", "write_locked")][4] == "true"


def test_commands_table_indexes_and_checks(database: Database) -> None:
    snapshot = _snapshot(database.url(OWNER))
    assert ("commands", "r", True, True) in snapshot["tables"]
    columns = {(r[1]): r for r in snapshot["columns"] if r[0] == "commands"}
    assert columns["params"][2:4] == ("jsonb", "NO")
    for nullable in (
        "retryable",
        "error",
        "vendor_ref",
        "issued_by_user_id",
        "issued_by_principal_id",
        "schedule_id",
        "finished_at",
    ):
        assert columns[nullable][3] == "YES", nullable
    assert "deleted_at" not in columns  # commands are never deleted
    indexes = {row[1]: row[2] for row in snapshot["indexes"] if row[0] == "commands"}
    assert indexes["ix_commands_tenant_id_device_id_created_at"].endswith(
        "USING btree (tenant_id, device_id, created_at DESC)"
    )
    assert indexes["ix_commands_created_at_pending"].endswith(
        "USING btree (created_at) WHERE (status = 'pending'::text)"
    )
    constraints = {row[1]: row[2] for row in snapshot["constraints"] if row[0] == "commands"}
    assert constraints["fk_commands_tenant_id_device_id_devices"] == (
        "FOREIGN KEY (tenant_id, device_id) REFERENCES devices(tenant_id, id)"
    )
    for name in ("status", "transport", "issued_by_exactly_one"):
        assert f"ck_commands_{name}" in constraints, name


def test_control_profiles_and_zone_schedules_tables(database: Database) -> None:
    snapshot = _snapshot(database.url(OWNER))
    assert ("control_profiles", "r", True, True) in snapshot["tables"]
    assert ("zone_schedules", "r", True, True) in snapshot["tables"]
    columns = {(r[0], r[1]): r for r in snapshot["columns"]}
    assert columns[("control_profiles", "steps")][2:4] == ("jsonb", "NO")
    assert columns[("zone_schedules", "enabled")][3:5] == ("NO", "true")
    assert columns[("zone_schedules", "last_boundary_at")][3] == "YES"
    indexes = {row[1]: row[2] for row in snapshot["indexes"]}
    assert indexes["uq_control_profiles_tenant_id_name_live"].endswith(
        "USING btree (tenant_id, lower(name)) WHERE (deleted_at IS NULL)"
    )
    assert indexes["uq_zone_schedules_tenant_id_zone_id_live"].endswith(
        "USING btree (tenant_id, zone_id) WHERE (deleted_at IS NULL)"
    )
    constraints = {(row[0], row[1]): row[2] for row in snapshot["constraints"]}
    assert constraints[("commands", "fk_commands_tenant_id_schedule_id_zone_schedules")] == (
        "FOREIGN KEY (tenant_id, schedule_id) REFERENCES zone_schedules(tenant_id, id)"
    )
    assert constraints[
        ("control_profiles", "fk_control_profiles_tenant_id_device_type_id_device_types")
    ].startswith("FOREIGN KEY (tenant_id, device_type_id) REFERENCES device_types")


def test_upload_mints_table(database: Database) -> None:
    snapshot = _snapshot(database.url(OWNER))
    assert ("upload_mints", "r", True, True) in snapshot["tables"]
    columns = {(r[0], r[1]): r for r in snapshot["columns"]}
    assert columns[("upload_mints", "minute")][2:4] == ("timestamp with time zone", "NO")
    assert columns[("upload_mints", "count")][3] == "NO"
    constraints = {(row[0], row[1]): row[2] for row in snapshot["constraints"]}
    assert constraints[("upload_mints", "pk_upload_mints")] == (
        "PRIMARY KEY (tenant_id, device_id, minute)"
    )
    assert constraints[("upload_mints", "fk_upload_mints_tenant_id_device_id_devices")] == (
        "FOREIGN KEY (tenant_id, device_id) REFERENCES devices(tenant_id, id)"
    )


def test_rate_counters_table(database: Database) -> None:
    snapshot = _snapshot(database.url(OWNER))
    assert ("rate_counters", "r", True, True) in snapshot["tables"]
    columns = {(r[0], r[1]): r for r in snapshot["columns"]}
    assert columns[("rate_counters", "purpose")][2:4] == ("text", "NO")
    assert columns[("rate_counters", "minute")][2:4] == ("timestamp with time zone", "NO")
    assert columns[("rate_counters", "count")][2:4] == ("integer", "NO")
    constraints = {(row[0], row[1]): row[2] for row in snapshot["constraints"]}
    assert constraints[("rate_counters", "pk_rate_counters")] == (
        "PRIMARY KEY (tenant_id, principal_id, purpose, minute)"
    )
    assert constraints[("rate_counters", "fk_rate_counters_tenant_id_tenants")] == (
        "FOREIGN KEY (tenant_id) REFERENCES tenants(id)"
    )
    indexes = {row[1]: row[2] for row in snapshot["indexes"]}
    assert indexes["ix_rate_counters_minute"].endswith("USING btree (minute)")


def test_events_table(database: Database) -> None:
    snapshot = _snapshot(database.url(OWNER))
    assert ("events", "r", True, True) in snapshot["tables"]
    columns = {(r[0], r[1]): r for r in snapshot["columns"]}
    assert columns[("events", "body")][2:4] == ("jsonb", "NO")
    assert columns[("events", "ts")][2:4] == ("timestamp with time zone", "NO")
    assert columns[("events", "received_at")][3] == "NO"
    constraints = {(row[0], row[1]): row[2] for row in snapshot["constraints"]}
    assert constraints[("events", "pk_events")] == "PRIMARY KEY (tenant_id, id)"
    assert constraints[("events", "fk_events_tenant_id_device_id_devices")] == (
        "FOREIGN KEY (tenant_id, device_id) REFERENCES devices(tenant_id, id)"
    )
    for name in ("source", "body_object"):
        assert ("events", f"ck_events_{name}") in constraints, name
    indexes = {row[1]: row[2] for row in snapshot["indexes"]}
    assert indexes["ix_events_tenant_id_device_id_ts"].endswith("(tenant_id, device_id, ts DESC)")
    assert indexes["ix_events_tenant_id_type_ts"].endswith("(tenant_id, type, ts DESC)")
    assert indexes["ix_events_tenant_id_site_id_ts"].endswith("(tenant_id, site_id, ts DESC)")
    assert indexes["ix_events_tenant_id_ts_id"].endswith("(tenant_id, ts DESC, id DESC)")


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


def test_receptions_table_partitions_indexes_and_functions(database: Database) -> None:
    snapshot = _snapshot(database.url(OWNER))
    assert ("receptions", "p", True, True) in snapshot["tables"]
    indexes = {row[1]: row[2] for row in snapshot["indexes"] if row[0] == "receptions"}
    assert indexes["pk_receptions"].endswith("USING btree (gateway_id, message_id, received_at)")
    assert indexes["ix_receptions_gateway_id_received_at"].endswith(
        "USING btree (gateway_id, received_at DESC)"
    )
    assert indexes["ix_receptions_device_id_received_at"].endswith(
        "USING btree (device_id, received_at DESC)"
    )
    assert indexes["ix_receptions_payload_sha256_received_at"].endswith(
        "USING btree (payload_sha256, received_at DESC)"
    )
    constraints = {row[1] for row in snapshot["constraints"] if row[0] == "receptions"}
    assert not any(name.startswith("fk_") for name in constraints)
    functions = {row[0]: row for row in snapshot["functions"]}
    for name in ("sentrel_ensure_reception_partition", "sentrel_drop_reception_partitions"):
        _, _, secdef, config, acl = functions[name]
        assert secdef, f"{name} is not SECURITY DEFINER"
        assert "search_path=public, pg_temp" in config
        assert "sentrel_app=X/" in acl
        assert "{=X" not in acl and ",=X" not in acl, f"{name}: PUBLIC can execute"


def test_alarm_rule_columns_and_checks(database: Database) -> None:
    snapshot = _snapshot(database.url(OWNER))
    columns = {(r[0], r[1]): r for r in snapshot["columns"]}
    rules = columns[("device_types", "alarm_rules")]
    assert rules[2:4] == ("jsonb", "NO") and "'[]'" in rules[4]
    assert columns[("device_types", "reporting_interval_seconds")][3] == "YES"
    assert columns[("device_types", "stale_after_seconds")][3] == "YES"
    in_service = columns[("devices", "in_service")]
    assert in_service[2:4] == ("boolean", "NO") and in_service[4] == "true"
    checks = {r[1]: r[2] for r in snapshot["constraints"] if r[0] == "device_types"}
    assert ">= 10" in checks["ck_device_types_reporting_interval_range"]
    assert "ck_device_types_stale_after_min" in checks
    assert "ck_device_types_stale_after_at_least_interval" in checks
    assert "ck_device_types_alarm_rules_array" in checks


def test_migration_adds_commands_default_empty(database: Database) -> None:
    snapshot = _snapshot(database.url(OWNER))
    columns = {(r[0], r[1]): r for r in snapshot["columns"]}
    commands = columns[("device_types", "commands")]
    assert commands[2:4] == ("jsonb", "NO") and "'[]'" in commands[4]
    checks = {r[1]: r[2] for r in snapshot["constraints"] if r[0] == "device_types"}
    assert "ck_device_types_commands_array" in checks


def test_alarms_table_indexes_and_checks(database: Database) -> None:
    snapshot = _snapshot(database.url(OWNER))
    assert ("alarms", "r", True, True) in snapshot["tables"]
    indexes = {row[1]: row[2] for row in snapshot["indexes"] if row[0] == "alarms"}
    assert indexes["uq_alarms_device_id_rule_key_open"].endswith(
        "USING btree (device_id, rule_key) WHERE ((status <> 'cleared'::text) "
        "AND (device_id IS NOT NULL))"
    )
    assert indexes["uq_alarms_gateway_id_rule_key_open"].endswith(
        "USING btree (gateway_id, rule_key) WHERE ((status <> 'cleared'::text) "
        "AND (gateway_id IS NOT NULL))"
    )
    assert "UNIQUE INDEX" in indexes["uq_alarms_device_id_rule_key_open"]
    assert "UNIQUE INDEX" in indexes["uq_alarms_gateway_id_rule_key_open"]
    assert indexes["ix_alarms_tenant_id_status_raised_at"].endswith(
        "USING btree (tenant_id, status, raised_at DESC)"
    )
    constraints = {row[1]: row[2] for row in snapshot["constraints"] if row[0] == "alarms"}
    assert constraints["fk_alarms_tenant_id_device_id_devices"] == (
        "FOREIGN KEY (tenant_id, device_id) REFERENCES devices(tenant_id, id)"
    )
    assert constraints["fk_alarms_tenant_id_gateway_id_gateways"] == (
        "FOREIGN KEY (tenant_id, gateway_id) REFERENCES gateways(tenant_id, id)"
    )
    for name in (
        "one_target",
        "kind",
        "rule_key_matches_kind",
        "severity",
        "status",
        "clear_reason",
        "cleared_fields",
    ):
        assert f"ck_alarms_{name}" in constraints, name
    triggers = {row[1] for row in snapshot["triggers"] if row[0] == "alarms"}
    assert triggers == {"alarms_set_updated_at"}


def test_vendor_integrations_table_and_gateway_linkage(database: Database) -> None:
    snapshot = _snapshot(database.url(OWNER))
    assert ("vendor_integrations", "r", True, True) in snapshot["tables"]
    columns = {(r[0], r[1]): r for r in snapshot["columns"]}
    assert columns[("vendor_integrations", "pull_interval_seconds")][4] == "300"
    assert columns[("vendor_integrations", "status")][3] == "NO"
    assert columns[("gateways", "integration_id")][3] == "YES"
    assert columns[("gateways", "consecutive_pull_failures")][4] == "0"
    assert columns[("gateways", "last_pull_error")][2] == "jsonb"
    indexes = {row[1]: row[2] for row in snapshot["indexes"] if row[0] == "vendor_integrations"}
    assert indexes["uq_vendor_integrations_tenant_id_name_live"].endswith(
        "USING btree (tenant_id, lower(name)) WHERE (deleted_at IS NULL)"
    )
    constraints = {row[1]: row[2] for row in snapshot["constraints"] if row[0] == "gateways"}
    assert constraints["fk_gateways_tenant_id_integration_id_vendor_integrations"] == (
        "FOREIGN KEY (tenant_id, integration_id) REFERENCES vendor_integrations(tenant_id, id)"
    )
    assert "ck_gateways_integration_iff_vendor_cloud" in constraints
    own = {row[1] for row in snapshot["constraints"] if row[0] == "vendor_integrations"}
    assert {
        "ck_vendor_integrations_base_url",
        "ck_vendor_integrations_credential_ref",
        "ck_vendor_integrations_pull_interval_range",
        "ck_vendor_integrations_status",
        "uq_vendor_integrations_tenant_id_id",
    } <= own
    triggers = {row[1] for row in snapshot["triggers"] if row[0] == "vendor_integrations"}
    assert triggers == {"vendor_integrations_set_updated_at"}


PARTITIONED_PARENTS = ("telemetry", "receptions")
# Tables used through raw SQL (``ratelimit``, upload mint counting) that deliberately have no ORM
# model, so a migrated database holds them and the models do not.
RAW_SQL_TABLES = frozenset({"rate_counters", "upload_mints"})
PARTITION_CHILD = re.compile(r"^(" + "|".join(PARTITIONED_PARENTS) + r")_y\d{4}m\d{2}$")


def _is_modelled(obj: Any, name: str | None, type_: str, reflected: bool, compare_to: Any) -> bool:
    """Keep only what the ORM models are supposed to describe.

    Two things are dropped, and only on the reflected (database) side. The monthly partition
    children of the partitioned tables, and the indexes Postgres propagates onto them: they are
    created at runtime by ``telemetry.partitions.ensure_months``, so they exist in a migrated
    database and in no model. And the ``RAW_SQL_TABLES`` with their indexes: no model by design.
    RLS policies, functions and triggers need no filter here: ``compare_metadata`` does not
    reflect them.
    """
    table = name if type_ == "table" else getattr(getattr(obj, "table", None), "name", None)
    if not reflected or table is None:
        return True
    return table not in RAW_SQL_TABLES and not PARTITION_CHILD.match(table)


def _drift(url: str) -> list[Any]:
    async def run() -> list[Any]:
        engine = create_async_engine(url, poolclass=NullPool)
        try:
            async with engine.connect() as conn:

                def compare(sync_conn: Any) -> list[Any]:
                    context = MigrationContext.configure(
                        sync_conn, opts={"include_object": _is_modelled}
                    )
                    return list(compare_metadata(context, Base.metadata))

                return await conn.run_sync(compare)
        finally:
            await engine.dispose()

    return asyncio.run(run())


def test_models_match_migrations(alembic_cfg_fresh_db: tuple[Config, str]) -> None:
    """Upgrading a fresh database to head leaves nothing for autogenerate to add or remove."""
    cfg, url = alembic_cfg_fresh_db
    command.upgrade(cfg, "head")
    assert _drift(url) == []


def test_every_migration_states_deploy_order() -> None:
    directory = Path(ScriptDirectory.from_config(alembic_config("postgresql://unused")).dir)
    allowed = {"Deploy: expand (migrate before code).", "Deploy: contract (code before migrate)."}
    files = sorted((directory / "versions").glob("*.py"))
    assert files
    for path in files:
        docstring = ast.get_docstring(ast.parse(path.read_text())) or ""
        stated = [line for line in docstring.splitlines() if line.startswith("Deploy:")]
        assert len(stated) == 1 and stated[0] in allowed, f"{path.name}: {stated}"
