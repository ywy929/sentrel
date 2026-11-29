"""plan coordinates

Where a site's zones, gateways and devices sit on its plan, in metres, so a console can draw
the building. Each is a nullable JSONB object, shaped and range-checked by the API.

Revision ID: 0026
Revises: 0025

Deploy: expand (migrate before code).
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0026"
down_revision = "0025"
branch_labels = None
depends_on = None

TABLES = ("sites", "zones", "gateways", "devices")


def upgrade() -> None:
    for table in TABLES:
        op.add_column(
            table, sa.Column("plan", postgresql.JSONB(astext_type=sa.Text()), nullable=True)
        )


def downgrade() -> None:
    for table in TABLES:
        op.drop_column(table, "plan")
