"""reception log (monthly partitions), its partition function and its retention function

Revision ID: 0010
Revises: 0009

Deploy: expand (migrate before code).
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from migrations.rls import (
    POLICY_NAME,
    disable_tenant_rls,
    enable_tenant_rls,
    tenant_policy_expression,
)

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None

APP_ROLE = "sentrel_app"

# Both functions take the same advisory lock (its own key, not telemetry's), so creating and
# dropping reception partitions never interleave.
LOCK_KEY = "hashtext('sentrel_reception_partitions')"

# Same shape and hardening as sentrel_ensure_telemetry_partition (0009).
ENSURE_PARTITION = """
CREATE FUNCTION sentrel_ensure_reception_partition(month date) RETURNS void
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $fn$
DECLARE
    first_day date := date_trunc('month', month)::date;
    next_first_day date := (date_trunc('month', month) + interval '1 month')::date;
    partition_name text := 'receptions_y' || to_char(first_day, 'YYYY') || 'm'
        || to_char(first_day, 'MM');
    policy_expression text := $policy$__POLICY__$policy$;
BEGIN
    PERFORM pg_advisory_xact_lock(__LOCK_KEY__);
    IF to_regclass(format('public.%I', partition_name)) IS NOT NULL THEN
        RETURN;
    END IF;
    EXECUTE format(
        'CREATE TABLE public.%I PARTITION OF public.receptions FOR VALUES FROM (%L) TO (%L)',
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

# Drops every partition of receptions (and only of receptions: children are found through
# pg_inherits) whose upper bound is at or before the cutoff, read as midnight UTC. The bound
# is read back from the catalogue, not the name; its text carries an explicit offset, so the
# session time zone cannot shift the comparison. Returns the dropped names, oldest first.
# The app role can call it, so the cutoff is clamped to the server's UTC date minus the
# retention: no argument can drop a month that is still inside the retention window.
DROP_PARTITIONS = """
CREATE FUNCTION sentrel_drop_reception_partitions(cutoff date) RETURNS SETOF text
LANGUAGE plpgsql
SECURITY DEFINER
SET search_path = public, pg_temp
AS $fn$
DECLARE
    child record;
    upper_bound timestamptz;
    effective_cutoff date := LEAST(
        cutoff, (now() AT TIME ZONE 'UTC')::date - __RETENTION_DAYS__
    );
BEGIN
    PERFORM pg_advisory_xact_lock(__LOCK_KEY__);
    FOR child IN
        SELECT c.oid, c.relname::text AS name,
            substring(pg_get_expr(c.relpartbound, c.oid) FROM 'TO \\(''([^'']+)''\\)') AS upper
        FROM pg_inherits i
        JOIN pg_class c ON c.oid = i.inhrelid
        WHERE i.inhparent = 'public.receptions'::regclass
        ORDER BY c.relname
    LOOP
        CONTINUE WHEN child.upper IS NULL;
        upper_bound := child.upper::timestamptz;
        IF upper_bound <= (effective_cutoff::timestamp AT TIME ZONE 'UTC') THEN
            EXECUTE format('DROP TABLE public.%I', child.name);
            RETURN NEXT child.name;
        END IF;
    END LOOP;
    RETURN;
END;
$fn$
"""

# Matches partitions.RECEPTION_RETENTION; the drop function never goes below it.
RETENTION_DAYS = 90

CURRENT_MONTH = "date_trunc('month', now() AT TIME ZONE 'UTC')::date"


def upgrade() -> None:
    op.create_table(
        "receptions",
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("gateway_id", sa.Uuid(), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("message_id", sa.Text(), nullable=False),
        sa.Column("device_id", sa.Uuid(), nullable=True),
        sa.Column("external_id", sa.Text(), nullable=False),
        sa.Column("payload_sha256", sa.LargeBinary(), nullable=False),
        sa.Column("payload_size", sa.Integer(), nullable=False),
        sa.Column("rssi", sa.SmallInteger(), nullable=True),
        sa.Column("snr", sa.REAL(), nullable=True),
        sa.Column("outcome", sa.Text(), nullable=False),
        sa.Column("reason", sa.Text(), nullable=True),
        sa.Column("detail", sa.Text(), nullable=True),
        sa.Column("accepted", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column("duplicates", sa.Integer(), nullable=False, server_default=sa.text("0")),
        sa.Column(
            "dropped_readings",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'{}'::jsonb"),
        ),
        sa.PrimaryKeyConstraint("gateway_id", "message_id", "received_at", name="pk_receptions"),
        sa.CheckConstraint(
            "char_length(message_id) BETWEEN 1 AND 128", name="ck_receptions_message_id_length"
        ),
        sa.CheckConstraint("outcome IN ('stored', 'dropped')", name="ck_receptions_outcome"),
        sa.CheckConstraint(
            "(reason IS NOT NULL) = (outcome = 'dropped')",
            name="ck_receptions_reason_when_dropped",
        ),
        sa.CheckConstraint("char_length(detail) <= 200", name="ck_receptions_detail_length"),
        postgresql_partition_by="RANGE (received_at)",
    )
    op.execute(
        "CREATE INDEX ix_receptions_gateway_id_received_at "
        "ON receptions (gateway_id, received_at DESC)"
    )
    op.execute(
        "CREATE INDEX ix_receptions_device_id_received_at "
        "ON receptions (device_id, received_at DESC)"
    )
    op.execute(
        "CREATE INDEX ix_receptions_payload_sha256_received_at "
        "ON receptions (payload_sha256, received_at DESC)"
    )
    enable_tenant_rls("receptions")

    for function in (ENSURE_PARTITION, DROP_PARTITIONS):
        op.execute(
            function.replace("__POLICY__", tenant_policy_expression())
            .replace("__POLICY_NAME__", POLICY_NAME)
            .replace("__APP_ROLE__", APP_ROLE)
            .replace("__LOCK_KEY__", LOCK_KEY)
            .replace("__RETENTION_DAYS__", str(RETENTION_DAYS))
        )
    for signature in (
        "sentrel_ensure_reception_partition(date)",
        "sentrel_drop_reception_partitions(date)",
    ):
        op.execute(f"REVOKE ALL ON FUNCTION {signature} FROM PUBLIC")
        op.execute(f"GRANT EXECUTE ON FUNCTION {signature} TO {APP_ROLE}")
    op.execute(f"SELECT sentrel_ensure_reception_partition({CURRENT_MONTH})")
    op.execute(f"SELECT sentrel_ensure_reception_partition(({CURRENT_MONTH} + 31))")


def downgrade() -> None:
    op.execute("DROP FUNCTION sentrel_drop_reception_partitions(date)")
    op.execute("DROP FUNCTION sentrel_ensure_reception_partition(date)")
    disable_tenant_rls("receptions")
    op.drop_table("receptions")  # drops every partition and index with it
