"""rate counters

A generic per-principal, per-purpose, per-minute call counter, so a rate limit holds across
API instances. The MCP door is its first user. Rows older than an hour are deleted as new
ones are written.

Revision ID: 0023
Revises: 0022

Deploy: expand (migrate before code).
"""

import sqlalchemy as sa
from alembic import op

from migrations.rls import disable_tenant_rls, enable_tenant_rls

revision = "0023"
down_revision = "0022"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "rate_counters",
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("principal_id", sa.Uuid(), nullable=False),
        sa.Column("purpose", sa.Text(), nullable=False),
        sa.Column("minute", sa.DateTime(timezone=True), nullable=False),
        sa.Column("count", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint(
            "tenant_id", "principal_id", "purpose", "minute", name="pk_rate_counters"
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name="fk_rate_counters_tenant_id_tenants"
        ),
    )
    op.create_index("ix_rate_counters_minute", "rate_counters", ["minute"])
    enable_tenant_rls("rate_counters")


def downgrade() -> None:
    disable_tenant_rls("rate_counters")
    op.drop_table("rate_counters")
