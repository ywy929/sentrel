"""alarm rules and silence settings on device types; in-service flag on devices

Revision ID: 0012
Revises: 0011

Deploy: expand (migrate before code).
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.add_column(
        "device_types",
        sa.Column(
            "alarm_rules",
            postgresql.JSONB(),
            nullable=False,
            server_default=sa.text("'[]'::jsonb"),
        ),
    )
    op.add_column("device_types", sa.Column("reporting_interval_seconds", sa.Integer()))
    op.add_column("device_types", sa.Column("stale_after_seconds", sa.Integer()))
    op.create_check_constraint(
        op.f("ck_device_types_reporting_interval_range"),
        "device_types",
        "reporting_interval_seconds BETWEEN 10 AND 86400",
    )
    op.create_check_constraint(
        op.f("ck_device_types_stale_after_min"),
        "device_types",
        "stale_after_seconds >= 10",
    )
    op.create_check_constraint(
        op.f("ck_device_types_stale_after_at_least_interval"),
        "device_types",
        "stale_after_seconds IS NULL OR reporting_interval_seconds IS NULL "
        "OR stale_after_seconds >= reporting_interval_seconds",
    )
    op.create_check_constraint(
        op.f("ck_device_types_alarm_rules_array"),
        "device_types",
        "jsonb_typeof(alarm_rules) = 'array'",
    )
    op.add_column(
        "devices",
        sa.Column("in_service", sa.Boolean(), nullable=False, server_default=sa.text("true")),
    )


def downgrade() -> None:
    op.drop_column("devices", "in_service")
    for name in (
        "alarm_rules_array",
        "stale_after_at_least_interval",
        "stale_after_min",
        "reporting_interval_range",
    ):
        op.drop_constraint(op.f(f"ck_device_types_{name}"), "device_types", type_="check")
    op.drop_column("device_types", "stale_after_seconds")
    op.drop_column("device_types", "reporting_interval_seconds")
    op.drop_column("device_types", "alarm_rules")
