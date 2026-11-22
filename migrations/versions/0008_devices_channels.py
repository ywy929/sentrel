"""devices and channels

Revision ID: 0008
Revises: 0007

Deploy: expand (migrate before code).
"""

import sqlalchemy as sa
from alembic import op

from migrations.rls import (
    add_updated_at_trigger,
    disable_tenant_rls,
    drop_updated_at_trigger,
    enable_tenant_rls,
)

revision = "0008"
down_revision = "0007"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "devices",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("zone_id", sa.Uuid(), nullable=False),
        sa.Column("gateway_id", sa.Uuid(), nullable=False),
        sa.Column("device_type_id", sa.Uuid(), nullable=False),
        sa.Column("external_id", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_devices"),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], name="fk_devices_tenant_id_tenants"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "zone_id"],
            ["zones.tenant_id", "zones.id"],
            name="fk_devices_tenant_id_zone_id_zones",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "gateway_id"],
            ["gateways.tenant_id", "gateways.id"],
            name="fk_devices_tenant_id_gateway_id_gateways",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "device_type_id"],
            ["device_types.tenant_id", "device_types.id"],
            name="fk_devices_tenant_id_device_type_id_device_types",
        ),
        sa.UniqueConstraint("tenant_id", "id", name="uq_devices_tenant_id_id"),
    )
    op.create_index("ix_devices_tenant_id", "devices", ["tenant_id"])
    op.create_index("ix_devices_zone_id", "devices", ["zone_id"])
    op.create_index("ix_devices_gateway_id", "devices", ["gateway_id"])
    op.create_index("ix_devices_device_type_id", "devices", ["device_type_id"])
    op.create_index(
        "uq_devices_tenant_id_external_id_live",
        "devices",
        ["tenant_id", "external_id"],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    enable_tenant_rls("devices")
    add_updated_at_trigger("devices")

    op.create_table(
        "channels",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("device_id", sa.Uuid(), nullable=False),
        sa.Column("key", sa.Text(), nullable=False),
        sa.Column("data_type", sa.Text(), nullable=False),
        sa.Column("unit", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.PrimaryKeyConstraint("id", name="pk_channels"),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name="fk_channels_tenant_id_tenants"
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "device_id"],
            ["devices.tenant_id", "devices.id"],
            name="fk_channels_tenant_id_device_id_devices",
        ),
        sa.UniqueConstraint("device_id", "key", name="uq_channels_device_id_key"),
        sa.CheckConstraint(
            "data_type IN ('number', 'integer', 'boolean', 'string')", name="data_type"
        ),
    )
    op.create_index("ix_channels_tenant_id", "channels", ["tenant_id"])
    enable_tenant_rls("channels")


def downgrade() -> None:
    disable_tenant_rls("channels")
    op.drop_index("ix_channels_tenant_id", table_name="channels")
    op.drop_table("channels")
    drop_updated_at_trigger("devices")
    disable_tenant_rls("devices")
    op.drop_index("uq_devices_tenant_id_external_id_live", table_name="devices")
    op.drop_index("ix_devices_device_type_id", table_name="devices")
    op.drop_index("ix_devices_gateway_id", table_name="devices")
    op.drop_index("ix_devices_zone_id", table_name="devices")
    op.drop_index("ix_devices_tenant_id", table_name="devices")
    op.drop_table("devices")
