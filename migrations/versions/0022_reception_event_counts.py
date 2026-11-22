"""reception event counts

A broker message may carry events beside its readings; the reception log records what became
of them. The columns are added to the partitioned parent, which adds them to every partition.

Revision ID: 0022
Revises: 0021

Deploy: expand (migrate before code).
"""

import sqlalchemy as sa
from alembic import op

revision = "0022"
down_revision = "0021"
branch_labels = None
depends_on = None

_COLUMNS = ("events_inserted", "events_ignored", "events_dropped")


def upgrade() -> None:
    for name in _COLUMNS:
        op.add_column(
            "receptions",
            sa.Column(name, sa.Integer(), server_default=sa.text("0"), nullable=False),
        )


def downgrade() -> None:
    for name in reversed(_COLUMNS):
        op.drop_column("receptions", name)
