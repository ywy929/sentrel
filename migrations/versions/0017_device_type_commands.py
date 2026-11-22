"""device types declare the commands they accept

Stored in the API's camelCase shape, like ``alarm_rules``.

Revision ID: 0017
Revises: 0016

Deploy: expand (migrate before code).
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0017"
down_revision = "0016"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "device_types",
        sa.Column(
            "commands", postgresql.JSONB(), nullable=False, server_default=sa.text("'[]'::jsonb")
        ),
    )
    op.create_check_constraint(
        op.f("ck_device_types_commands_array"),
        "device_types",
        "jsonb_typeof(commands) = 'array'",
    )


def downgrade() -> None:
    op.drop_constraint(op.f("ck_device_types_commands_array"), "device_types", type_="check")
    op.drop_column("device_types", "commands")
