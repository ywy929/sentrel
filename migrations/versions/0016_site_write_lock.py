"""per-site write lock and its audit trail

Every existing site becomes locked: ``write_locked`` is NOT NULL DEFAULT true.

Revision ID: 0016
Revises: 0015

Deploy: expand (migrate before code).
"""

import sqlalchemy as sa
from alembic import op

from migrations.rls import disable_tenant_rls, enable_tenant_rls

revision = "0016"
down_revision = "0015"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "sites",
        sa.Column("write_locked", sa.Boolean(), nullable=False, server_default=sa.text("true")),
    )
    op.create_table(
        "site_write_lock_events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("site_id", sa.Uuid(), nullable=False),
        sa.Column("locked_before", sa.Boolean(), nullable=False),
        sa.Column("locked_after", sa.Boolean(), nullable=False),
        sa.Column("changed_by_user_id", sa.Uuid(), nullable=True),
        sa.Column("changed_by_principal_id", sa.Uuid(), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.PrimaryKeyConstraint("id", name="pk_site_write_lock_events"),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name="fk_site_write_lock_events_tenant_id_tenants"
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "site_id"],
            ["sites.tenant_id", "sites.id"],
            name="fk_site_write_lock_events_tenant_id_site_id_sites",
        ),
        sa.CheckConstraint(
            "(changed_by_user_id IS NULL) <> (changed_by_principal_id IS NULL)",
            name="changed_by_exactly_one",
        ),
    )
    op.create_index("ix_site_write_lock_events_tenant_id", "site_write_lock_events", ["tenant_id"])
    op.create_index("ix_site_write_lock_events_site_id", "site_write_lock_events", ["site_id"])
    # Default privileges from 0001 already grant the app role DML on this table.
    enable_tenant_rls("site_write_lock_events")


def downgrade() -> None:
    disable_tenant_rls("site_write_lock_events")
    op.drop_table("site_write_lock_events")
    op.drop_column("sites", "write_locked")
