"""index memberships.user_id

Revision ID: 0005
Revises: 0004

Deploy: expand (migrate before code).
"""

from alembic import op

revision = "0005"
down_revision = "0004"
branch_labels = None
depends_on = None


def upgrade() -> None:
    # Sign-in and every request look memberships up by user; the unique (tenant_id, user_id)
    # index cannot serve a lookup on user_id alone.
    op.create_index("ix_memberships_user_id", "memberships", ["user_id"])


def downgrade() -> None:
    op.drop_index("ix_memberships_user_id", table_name="memberships")
