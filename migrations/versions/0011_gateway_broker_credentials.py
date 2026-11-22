"""gateway broker credentials: the sha256 of a gateway's broker secret and when it was issued

Revision ID: 0011
Revises: 0010

Deploy: expand (migrate before code).
"""

import sqlalchemy as sa
from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("gateways", sa.Column("broker_secret_hash", sa.Text(), nullable=True))
    op.add_column(
        "gateways", sa.Column("broker_secret_issued_at", sa.DateTime(timezone=True), nullable=True)
    )


def downgrade() -> None:
    op.drop_column("gateways", "broker_secret_issued_at")
    op.drop_column("gateways", "broker_secret_hash")
