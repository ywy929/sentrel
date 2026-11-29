"""presentation declarations on device types

A device type may say what kind of equipment it is, which service it belongs to, and which of
its channels a console shows first. Channel declarations live in the channels JSONB already.

Revision ID: 0025
Revises: 0024

Deploy: expand (migrate before code).
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0025"
down_revision = "0024"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column("device_types", sa.Column("kind", sa.Text(), nullable=True))
    op.add_column("device_types", sa.Column("service", sa.Text(), nullable=True))
    op.add_column(
        "device_types",
        sa.Column(
            "lead",
            postgresql.JSONB(astext_type=sa.Text()),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )
    op.create_check_constraint("lead_array", "device_types", "jsonb_typeof(lead) = 'array'")


def downgrade() -> None:
    op.drop_constraint("lead_array", "device_types", type_="check")
    op.drop_column("device_types", "lead")
    op.drop_column("device_types", "service")
    op.drop_column("device_types", "kind")
