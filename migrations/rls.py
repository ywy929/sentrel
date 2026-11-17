"""Row-level security and trigger helpers for use inside migrations.

Every tenant-scoped table gets ``enable_tenant_rls`` and, if it has ``updated_at``,
``add_updated_at_trigger``. The policy admits a row when the transaction is in system scope,
or in tenant scope with a matching tenant id. With no scope set, nothing matches: zero rows
are visible and every write fails the WITH CHECK.
"""

from alembic import op

POLICY_NAME = "tenant_isolation"

_POLICY_EXPRESSION = """\
current_setting('app.scope', true) = 'system'
OR (current_setting('app.scope', true) = 'tenant'
    AND {column} = nullif(current_setting('app.tenant_id', true), '')::uuid)"""


def tenant_policy_expression(tenant_column: str = "tenant_id") -> str:
    return _POLICY_EXPRESSION.format(column=tenant_column)


def enable_tenant_rls(table: str, tenant_column: str = "tenant_id") -> None:
    expression = tenant_policy_expression(tenant_column)
    op.execute(f"ALTER TABLE {table} ENABLE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {table} FORCE ROW LEVEL SECURITY")
    op.execute(
        f"CREATE POLICY {POLICY_NAME} ON {table} FOR ALL "
        f"USING ({expression}) WITH CHECK ({expression})"
    )


def disable_tenant_rls(table: str) -> None:
    op.execute(f"DROP POLICY IF EXISTS {POLICY_NAME} ON {table}")
    op.execute(f"ALTER TABLE {table} NO FORCE ROW LEVEL SECURITY")
    op.execute(f"ALTER TABLE {table} DISABLE ROW LEVEL SECURITY")


def add_updated_at_trigger(table: str) -> None:
    """Keep ``updated_at`` current on every UPDATE, ORM or raw SQL (needs set_updated_at())."""
    op.execute(
        f"CREATE TRIGGER {table}_set_updated_at BEFORE UPDATE ON {table} "
        "FOR EACH ROW EXECUTE FUNCTION set_updated_at()"
    )


def drop_updated_at_trigger(table: str) -> None:
    op.execute(f"DROP TRIGGER IF EXISTS {table}_set_updated_at ON {table}")
