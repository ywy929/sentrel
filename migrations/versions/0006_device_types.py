"""device types

Revision ID: 0006
Revises: 0005

Deploy: expand (migrate before code).
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

from migrations.rls import (
    add_updated_at_trigger,
    disable_tenant_rls,
    drop_updated_at_trigger,
    enable_tenant_rls,
)

revision = "0006"
down_revision = "0005"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "device_types",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        sa.Column("decoder", sa.Text(), nullable=False),
        sa.Column("channels", JSONB(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_device_types"),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name="fk_device_types_tenant_id_tenants"
        ),
        sa.UniqueConstraint("tenant_id", "id", name="uq_device_types_tenant_id_id"),
    )
    op.create_index("ix_device_types_tenant_id", "device_types", ["tenant_id"])
    op.create_index(
        "uq_device_types_tenant_id_name_live",
        "device_types",
        ["tenant_id", sa.text("lower(name)")],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    enable_tenant_rls("device_types")
    add_updated_at_trigger("device_types")


def downgrade() -> None:
    drop_updated_at_trigger("device_types")
    disable_tenant_rls("device_types")
    op.drop_index("uq_device_types_tenant_id_name_live", table_name="device_types")
    op.drop_index("ix_device_types_tenant_id", table_name="device_types")
    op.drop_table("device_types")
