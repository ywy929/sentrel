"""service principals (machine credentials)

Revision ID: 0003
Revises: 0002

Deploy: expand (migrate before code).
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from migrations.rls import disable_tenant_rls, enable_tenant_rls

revision = "0003"
down_revision = "0002"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "service_principals",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("key_prefix", sa.Text(), nullable=False),
        sa.Column("key_hash", sa.Text(), nullable=False),
        sa.Column("scopes", postgresql.ARRAY(sa.Text()), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("revoked_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_service_principals"),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name="fk_service_principals_tenant_id_tenants"
        ),
        sa.UniqueConstraint("key_prefix", name="uq_service_principals_key_prefix"),
    )
    op.create_index("ix_service_principals_tenant_id", "service_principals", ["tenant_id"])
    enable_tenant_rls("service_principals")
    # Default privileges from 0001 already grant the app role DML on this table.


def downgrade() -> None:
    disable_tenant_rls("service_principals")
    op.drop_index("ix_service_principals_tenant_id", table_name="service_principals")
    op.drop_table("service_principals")
