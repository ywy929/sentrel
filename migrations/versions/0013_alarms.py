"""alarms: one row per alarm; a partial unique index per target kind dedups open alarms

Revision ID: 0013
Revises: 0012

Deploy: expand (migrate before code).
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from migrations.rls import (
    add_updated_at_trigger,
    disable_tenant_rls,
    drop_updated_at_trigger,
    enable_tenant_rls,
)

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None

KINDS = "'threshold', 'silence', 'gateway_silence'"
SEVERITIES = "'critical', 'major', 'minor', 'warning'"
STATUSES = "'active', 'acknowledged', 'shelved', 'cleared'"
CLEAR_REASONS = "'recovered', 'manual', 'rule_removed', 'not_in_service', 'target_deleted'"


def _timestamp(name: str, nullable: bool = True) -> sa.Column[object]:
    return sa.Column(name, sa.DateTime(timezone=True), nullable=nullable)


def upgrade() -> None:
    op.create_table(
        "alarms",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("device_id", sa.Uuid(), nullable=True),
        sa.Column("gateway_id", sa.Uuid(), nullable=True),
        sa.Column("rule_key", sa.Text(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("severity", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'active'")),
        sa.Column("condition", sa.Text(), nullable=True),
        _timestamp("raised_at", nullable=False),
        _timestamp("last_evaluated_at", nullable=False),
        sa.Column("last_value", postgresql.JSONB(), nullable=True),
        _timestamp("acknowledged_at"),
        sa.Column("acknowledged_by", sa.Uuid(), nullable=True),
        _timestamp("shelved_at"),
        _timestamp("shelved_until"),
        sa.Column("shelved_by", sa.Uuid(), nullable=True),
        _timestamp("cleared_at"),
        sa.Column("cleared_by", sa.Uuid(), nullable=True),
        sa.Column("clear_reason", sa.Text(), nullable=True),
        sa.Column("notes", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.PrimaryKeyConstraint("id", name="pk_alarms"),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], name="fk_alarms_tenant_id_tenants"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "device_id"],
            ["devices.tenant_id", "devices.id"],
            name="fk_alarms_tenant_id_device_id_devices",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "gateway_id"],
            ["gateways.tenant_id", "gateways.id"],
            name="fk_alarms_tenant_id_gateway_id_gateways",
        ),
        sa.CheckConstraint("num_nonnulls(device_id, gateway_id) = 1", name="one_target"),
        sa.CheckConstraint(f"kind IN ({KINDS})", name="kind"),
        sa.CheckConstraint(
            "(kind = 'threshold' AND rule_key LIKE 'threshold:_%') "
            "OR (kind <> 'threshold' AND rule_key = kind)",
            name="rule_key_matches_kind",
        ),
        sa.CheckConstraint(f"severity IN ({SEVERITIES})", name="severity"),
        sa.CheckConstraint(f"status IN ({STATUSES})", name="status"),
        sa.CheckConstraint(f"clear_reason IN ({CLEAR_REASONS})", name="clear_reason"),
        sa.CheckConstraint(
            "(status = 'cleared') = (cleared_at IS NOT NULL) "
            "AND (status = 'cleared') = (clear_reason IS NOT NULL)",
            name="cleared_fields",
        ),
        sa.CheckConstraint(
            "status <> 'acknowledged' OR acknowledged_at IS NOT NULL",
            name="acknowledged_fields",
        ),
        sa.CheckConstraint(
            "status <> 'shelved' OR shelved_until IS NOT NULL", name="shelved_fields"
        ),
    )
    op.create_index(
        "uq_alarms_device_id_rule_key_open",
        "alarms",
        ["device_id", "rule_key"],
        unique=True,
        postgresql_where=sa.text("status <> 'cleared' AND device_id IS NOT NULL"),
    )
    op.create_index(
        "uq_alarms_gateway_id_rule_key_open",
        "alarms",
        ["gateway_id", "rule_key"],
        unique=True,
        postgresql_where=sa.text("status <> 'cleared' AND gateway_id IS NOT NULL"),
    )
    op.execute(
        "CREATE INDEX ix_alarms_tenant_id_status_raised_at "
        "ON alarms (tenant_id, status, raised_at DESC)"
    )
    enable_tenant_rls("alarms")
    add_updated_at_trigger("alarms")


def downgrade() -> None:
    drop_updated_at_trigger("alarms")
    disable_tenant_rls("alarms")
    op.drop_index("ix_alarms_tenant_id_status_raised_at", table_name="alarms")
    op.drop_index("uq_alarms_gateway_id_rule_key_open", table_name="alarms")
    op.drop_index("uq_alarms_device_id_rule_key_open", table_name="alarms")
    op.drop_table("alarms")
