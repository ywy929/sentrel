"""events list index

``GET /events`` with no filter orders a tenant's events by ``ts`` then ``id``; none of the
filtered indexes serves that, so every page sorted all of them.

Revision ID: 0024
Revises: 0023

Deploy: expand (migrate before code).
"""

import sqlalchemy as sa
from alembic import op

revision = "0024"
down_revision = "0023"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_index(
        "ix_events_tenant_id_ts_id", "events", ["tenant_id", sa.text("ts DESC"), sa.text("id DESC")]
    )


def downgrade() -> None:
    op.drop_index("ix_events_tenant_id_ts_id", table_name="events")
