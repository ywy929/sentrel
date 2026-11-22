"""sites and zones

Revision ID: 0004
Revises: 0003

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

revision = "0004"
down_revision = "0003"
branch_labels = None
depends_on = None


def _timestamps() -> list[sa.Column]:  # type: ignore[type-arg]
    return [
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    ]


def upgrade() -> None:
    op.create_table(
        "sites",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("slug", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("timezone", sa.Text(), nullable=False),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name="pk_sites"),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], name="fk_sites_tenant_id_tenants"),
        sa.UniqueConstraint("tenant_id", "id", name="uq_sites_tenant_id_id"),
    )
    op.create_index("ix_sites_tenant_id", "sites", ["tenant_id"])
    op.create_index(
        "uq_sites_tenant_id_slug_live",
        "sites",
        ["tenant_id", "slug"],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    enable_tenant_rls("sites")
    add_updated_at_trigger("sites")

    op.create_table(
        "zones",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("site_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("description", sa.Text(), nullable=True),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name="pk_zones"),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], name="fk_zones_tenant_id_tenants"),
        # Composite: the database refuses a zone whose tenant differs from its site's tenant.
        sa.ForeignKeyConstraint(
            ["tenant_id", "site_id"],
            ["sites.tenant_id", "sites.id"],
            name="fk_zones_tenant_id_site_id_sites",
        ),
    )
    op.create_index("ix_zones_tenant_id", "zones", ["tenant_id"])
    op.create_index("ix_zones_site_id", "zones", ["site_id"])
    op.create_index(
        "uq_zones_site_id_name_live",
        "zones",
        ["site_id", sa.text("lower(name)")],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    enable_tenant_rls("zones")
    add_updated_at_trigger("zones")
    # Default privileges from 0001 already grant the app role DML on these tables.


def downgrade() -> None:
    drop_updated_at_trigger("zones")
    disable_tenant_rls("zones")
    op.drop_index("uq_zones_site_id_name_live", table_name="zones")
    op.drop_index("ix_zones_site_id", table_name="zones")
    op.drop_index("ix_zones_tenant_id", table_name="zones")
    op.drop_table("zones")

    drop_updated_at_trigger("sites")
    disable_tenant_rls("sites")
    op.drop_index("uq_sites_tenant_id_slug_live", table_name="sites")
    op.drop_index("ix_sites_tenant_id", table_name="sites")
    op.drop_table("sites")
