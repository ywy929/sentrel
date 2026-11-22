"""telemetry history (monthly partitions), latest values, and the partition function

Revision ID: 0009
Revises: 0008

Deploy: expand (migrate before code).
"""

import sqlalchemy as sa
from alembic import op

from migrations.rls import (
    POLICY_NAME,
    add_updated_at_trigger,
    disable_tenant_rls,
    drop_updated_at_trigger,
    enable_tenant_rls,
    tenant_policy_expression,
)

revision = "0009"
down_revision = "0008"
branch_labels = None
depends_on = None

APP_ROLE = "sentrel_app"
ONE_VALUE = "num_nonnulls(val_num, val_bool, val_str) = 1"

# Creates the month's partition if it is missing. SECURITY DEFINER so the app role can call it
# without owning anything; the advisory lock serialises concurrent callers, so the second one
# finds the partition the first created. Each partition carries the standard policy, forced,
# and the app role has no privileges on it: reads and writes go through the parent.
# Bounds are written with an explicit +00 so the session time zone never shifts them.
ENSURE_PARTITION = """
CREATE FUNCTION sentrel_ensure_telemetry_partition(month date) RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $fn$
DECLARE
    first_day date := date_trunc('month', month)::date;
    next_first_day date := (date_trunc('month', month) + interval '1 month')::date;
    partition_name text := 'telemetry_y' || to_char(first_day, 'YYYY') || 'm'
        || to_char(first_day, 'MM');
    policy_expression text := $policy$__POLICY__$policy$;
BEGIN
    PERFORM pg_advisory_xact_lock(hashtext('sentrel_ensure_telemetry_partition'));
    IF to_regclass(format('public.%I', partition_name)) IS NOT NULL THEN
        RETURN;
    END IF;
    EXECUTE format(
        'CREATE TABLE public.%I PARTITION OF public.telemetry FOR VALUES FROM (%L) TO (%L)',
        partition_name,
        to_char(first_day, 'YYYY-MM-DD') || ' 00:00:00+00',
        to_char(next_first_day, 'YYYY-MM-DD') || ' 00:00:00+00'
    );
    EXECUTE format('ALTER TABLE public.%I ENABLE ROW LEVEL SECURITY', partition_name);
    EXECUTE format('ALTER TABLE public.%I FORCE ROW LEVEL SECURITY', partition_name);
    EXECUTE format(
        'CREATE POLICY __POLICY_NAME__ ON public.%I FOR ALL USING (%s) WITH CHECK (%s)',
        partition_name, policy_expression, policy_expression
    );
    EXECUTE format('REVOKE ALL ON public.%I FROM __APP_ROLE__', partition_name);
END;
$fn$
"""

CURRENT_MONTH = "date_trunc('month', now() AT TIME ZONE 'UTC')::date"


def _value_columns() -> list[sa.Column[object]]:
    return [
        sa.Column("val_num", sa.Double(), nullable=True),
        sa.Column("val_bool", sa.Boolean(), nullable=True),
        sa.Column("val_str", sa.Text(), nullable=True),
    ]


def upgrade() -> None:
    op.create_table(
        "telemetry",
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("device_id", sa.Uuid(), nullable=False),
        sa.Column("channel_key", sa.Text(), nullable=False),
        sa.Column("ts", sa.DateTime(timezone=True), nullable=False),
        *_value_columns(),
        sa.Column(
            "received_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint("device_id", "channel_key", "ts", name="pk_telemetry"),
        sa.CheckConstraint(ONE_VALUE, name="ck_telemetry_one_value"),
        postgresql_partition_by="RANGE (ts)",
    )
    enable_tenant_rls("telemetry")

    op.create_table(
        "telemetry_latest",
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("device_id", sa.Uuid(), nullable=False),
        sa.Column("channel_key", sa.Text(), nullable=False),
        sa.Column("ts", sa.DateTime(timezone=True), nullable=False),
        *_value_columns(),
        sa.Column(
            "updated_at",
            sa.DateTime(timezone=True),
            nullable=False,
            server_default=sa.func.now(),
        ),
        sa.PrimaryKeyConstraint("device_id", "channel_key", name="pk_telemetry_latest"),
        sa.CheckConstraint(ONE_VALUE, name="ck_telemetry_latest_one_value"),
    )
    enable_tenant_rls("telemetry_latest")
    add_updated_at_trigger("telemetry_latest")

    op.execute(
        ENSURE_PARTITION.replace("__POLICY__", tenant_policy_expression())
        .replace("__POLICY_NAME__", POLICY_NAME)
        .replace("__APP_ROLE__", APP_ROLE)
    )
    op.execute("REVOKE ALL ON FUNCTION sentrel_ensure_telemetry_partition(date) FROM PUBLIC")
    op.execute(f"GRANT EXECUTE ON FUNCTION sentrel_ensure_telemetry_partition(date) TO {APP_ROLE}")
    op.execute(f"SELECT sentrel_ensure_telemetry_partition({CURRENT_MONTH})")
    op.execute(f"SELECT sentrel_ensure_telemetry_partition(({CURRENT_MONTH} + 31))")


def downgrade() -> None:
    op.execute("DROP FUNCTION sentrel_ensure_telemetry_partition(date)")
    drop_updated_at_trigger("telemetry_latest")
    disable_tenant_rls("telemetry_latest")
    op.drop_table("telemetry_latest")
    disable_tenant_rls("telemetry")
    op.drop_table("telemetry")  # drops every partition with it
