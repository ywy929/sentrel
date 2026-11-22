"""control profiles and zone schedules

A profile is a day's plan of commands for one device type; a schedule attaches one profile to
one zone. Commands issued by a schedule now reference it.

Revision ID: 0019
Revises: 0018

Deploy: expand (migrate before code).
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from migrations.rls import (
    add_updated_at_trigger,
    disable_tenant_rls,
    drop_updated_at_trigger,
    enable_tenant_rls,
)

revision = "0019"
down_revision = "0018"
branch_labels = None
depends_on = None


def _timestamps() -> list[sa.Column[object]]:
    return [
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
    ]


def upgrade() -> None:
    op.create_table(
        "control_profiles",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("device_type_id", sa.Uuid(), nullable=False),
        sa.Column("steps", postgresql.JSONB(), nullable=False),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name="pk_control_profiles"),
        sa.UniqueConstraint("tenant_id", "id", name="uq_control_profiles_tenant_id_id"),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name="fk_control_profiles_tenant_id_tenants"
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "device_type_id"],
            ["device_types.tenant_id", "device_types.id"],
            name="fk_control_profiles_tenant_id_device_type_id_device_types",
        ),
        sa.CheckConstraint("jsonb_typeof(steps) = 'array'", name="steps_array"),
    )
    op.create_index("ix_control_profiles_tenant_id", "control_profiles", ["tenant_id"])
    op.create_index("ix_control_profiles_device_type_id", "control_profiles", ["device_type_id"])
    op.create_index(
        "uq_control_profiles_tenant_id_name_live",
        "control_profiles",
        ["tenant_id", sa.text("lower(name)")],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    enable_tenant_rls("control_profiles")
    add_updated_at_trigger("control_profiles")

    op.create_table(
        "zone_schedules",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("zone_id", sa.Uuid(), nullable=False),
        sa.Column("profile_id", sa.Uuid(), nullable=False),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("last_boundary_at", sa.DateTime(timezone=True), nullable=True),
        *_timestamps(),
        sa.PrimaryKeyConstraint("id", name="pk_zone_schedules"),
        sa.UniqueConstraint("tenant_id", "id", name="uq_zone_schedules_tenant_id_id"),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name="fk_zone_schedules_tenant_id_tenants"
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "zone_id"],
            ["zones.tenant_id", "zones.id"],
            name="fk_zone_schedules_tenant_id_zone_id_zones",
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "profile_id"],
            ["control_profiles.tenant_id", "control_profiles.id"],
            name="fk_zone_schedules_tenant_id_profile_id_control_profiles",
        ),
    )
    op.create_index("ix_zone_schedules_tenant_id", "zone_schedules", ["tenant_id"])
    op.create_index("ix_zone_schedules_profile_id", "zone_schedules", ["profile_id"])
    op.create_index(
        "uq_zone_schedules_tenant_id_zone_id_live",
        "zone_schedules",
        ["tenant_id", "zone_id"],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    enable_tenant_rls("zone_schedules")
    add_updated_at_trigger("zone_schedules")

    op.create_foreign_key(
        "fk_commands_tenant_id_schedule_id_zone_schedules",
        "commands",
        "zone_schedules",
        ["tenant_id", "schedule_id"],
        ["tenant_id", "id"],
    )


def downgrade() -> None:
    op.drop_constraint(
        "fk_commands_tenant_id_schedule_id_zone_schedules", "commands", type_="foreignkey"
    )
    drop_updated_at_trigger("zone_schedules")
    disable_tenant_rls("zone_schedules")
    op.drop_table("zone_schedules")
    drop_updated_at_trigger("control_profiles")
    disable_tenant_rls("control_profiles")
    op.drop_table("control_profiles")
