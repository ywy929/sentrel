"""index gateways by integration, for the pull's gateway listing and integration deletes

Revision ID: 0015
Revises: 0014

Deploy: expand (migrate before code).
"""

import sqlalchemy as sa
from alembic import op

revision = "0015"
down_revision = "0014"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_gateways_integration_id",
        "gateways",
        ["integration_id"],
        postgresql_where=sa.text("integration_id IS NOT NULL"),
    )


def downgrade() -> None:
    op.drop_index("ix_gateways_integration_id", table_name="gateways")
