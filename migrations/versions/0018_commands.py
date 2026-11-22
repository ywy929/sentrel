"""device commands

One row per command to one device, never deleted. ``schedule_id`` gets its foreign key with
the schedules table.

Revision ID: 0018
Revises: 0017

Deploy: expand (migrate before code).
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from migrations.rls import disable_tenant_rls, enable_tenant_rls

revision = "0018"
down_revision = "0017"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "commands",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("device_id", sa.Uuid(), nullable=False),
        sa.Column("site_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("params", postgresql.JSONB(), nullable=False),
        sa.Column("transport", sa.Text(), nullable=False),
        sa.Column("status", sa.Text(), nullable=False),
        sa.Column("retryable", sa.Boolean(), nullable=True),
        sa.Column("error", postgresql.JSONB(), nullable=True),
        sa.Column("vendor_ref", sa.Text(), nullable=True),
        sa.Column("issued_by_user_id", sa.Uuid(), nullable=True),
        sa.Column("issued_by_principal_id", sa.Uuid(), nullable=True),
        sa.Column("schedule_id", sa.Uuid(), nullable=True),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("finished_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_commands"),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name="fk_commands_tenant_id_tenants"
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "device_id"],
            ["devices.tenant_id", "devices.id"],
            name="fk_commands_tenant_id_device_id_devices",
        ),
        sa.CheckConstraint("status IN ('pending', 'dispatched', 'rejected')", name="status"),
        sa.CheckConstraint("transport IN ('broker', 'vendor_api')", name="transport"),
        sa.CheckConstraint(
            "num_nonnulls(issued_by_user_id, issued_by_principal_id, schedule_id) = 1",
            name="issued_by_exactly_one",
        ),
    )
    op.execute(
        "CREATE INDEX ix_commands_tenant_id_device_id_created_at "
        "ON commands (tenant_id, device_id, created_at DESC)"
    )
    op.create_index(
        "ix_commands_created_at_pending",
        "commands",
        ["created_at"],
        postgresql_where=sa.text("status = 'pending'"),
    )
    # Default privileges from 0001 already grant the app role DML on this table.
    enable_tenant_rls("commands")


def downgrade() -> None:
    disable_tenant_rls("commands")
    op.drop_table("commands")
