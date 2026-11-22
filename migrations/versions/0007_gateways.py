"""gateways

Revision ID: 0007
Revises: 0006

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

revision = "0007"
down_revision = "0006"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Target of Task 3's composite foreign key from devices to zones.
    op.create_unique_constraint("uq_zones_tenant_id_id", "zones", ["tenant_id", "id"])
    op.create_table(
        "gateways",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("site_id", sa.Uuid(), nullable=False),
        sa.Column("kind", sa.Text(), nullable=False),
        sa.Column("transport", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("hardware_id", sa.Text(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_gateways"),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name="fk_gateways_tenant_id_tenants"
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "site_id"],
            ["sites.tenant_id", "sites.id"],
            name="fk_gateways_tenant_id_site_id_sites",
        ),
        sa.UniqueConstraint("tenant_id", "id", name="uq_gateways_tenant_id_id"),
        sa.CheckConstraint("kind IN ('physical', 'vendor_cloud', 'self_reporting')", name="kind"),
        sa.CheckConstraint("transport IN ('broker', 'vendor_api')", name="transport"),
        sa.CheckConstraint(
            "(kind = 'vendor_cloud') = (transport = 'vendor_api')", name="kind_transport"
        ),
    )
    op.create_index("ix_gateways_tenant_id", "gateways", ["tenant_id"])
    op.create_index("ix_gateways_site_id", "gateways", ["site_id"])
    op.create_index(
        "uq_gateways_tenant_id_hardware_id_live",
        "gateways",
        ["tenant_id", "hardware_id"],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL AND hardware_id IS NOT NULL"),
    )
    enable_tenant_rls("gateways")
    add_updated_at_trigger("gateways")


def downgrade() -> None:
    drop_updated_at_trigger("gateways")
    disable_tenant_rls("gateways")
    op.drop_index("uq_gateways_tenant_id_hardware_id_live", table_name="gateways")
    op.drop_index("ix_gateways_site_id", table_name="gateways")
    op.drop_index("ix_gateways_tenant_id", table_name="gateways")
    op.drop_table("gateways")
    op.drop_constraint("uq_zones_tenant_id_id", "zones", type_="unique")
