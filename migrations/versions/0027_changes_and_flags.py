"""changes and channel flags

``changes``: one row per changed field (device edits, service status with its note, a type's
thresholds, a site's write lock, sensor flags), append-only, written in the change's own
transaction. ``channel_flags``: a device's channel marked faulty or uncalibrated, keyed by the
channel key so it outlives the channel row.

Revision ID: 0027
Revises: 0026

Deploy: expand (migrate before code).
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from migrations.rls import disable_tenant_rls, enable_tenant_rls

revision = "0027"
down_revision = "0026"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "changes",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("entity", sa.Text(), nullable=False),
        sa.Column("entity_id", sa.Uuid(), nullable=False),
        sa.Column("site_id", sa.Uuid(), nullable=True),
        sa.Column("field", sa.Text(), nullable=False),
        sa.Column("before", postgresql.JSONB(none_as_null=True), nullable=True),
        sa.Column("after", postgresql.JSONB(none_as_null=True), nullable=True),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("actor_id", sa.Uuid(), nullable=False),
        sa.Column("actor_kind", sa.Text(), nullable=False),
        sa.Column(
            "created_at",
            sa.DateTime(timezone=True),
            server_default=sa.text("clock_timestamp()"),
            nullable=False,
        ),
        sa.PrimaryKeyConstraint("id", name="pk_changes"),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], name="fk_changes_tenant_id_tenants"),
        sa.CheckConstraint(
            "entity IN ('device', 'device_type', 'site', 'channel_flag')", name="entity"
        ),
        sa.CheckConstraint("actor_kind IN ('user', 'service')", name="actor_kind"),
        sa.CheckConstraint("char_length(note) <= 500", name="note_length"),
    )
    op.create_index(
        "ix_changes_tenant_id_entity_id",
        "changes",
        ["tenant_id", "entity_id", sa.text("created_at DESC")],
    )
    op.create_index(
        "ix_changes_tenant_id_site_id",
        "changes",
        ["tenant_id", "site_id", sa.text("created_at DESC")],
    )
    enable_tenant_rls("changes")

    op.create_table(
        "channel_flags",
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("device_id", sa.Uuid(), nullable=False),
        sa.Column("channel_key", sa.Text(), nullable=False),
        sa.Column("state", sa.Text(), nullable=False),
        sa.Column("note", sa.Text(), nullable=True),
        sa.Column("set_by_id", sa.Uuid(), nullable=False),
        sa.Column("set_by_kind", sa.Text(), nullable=False),
        sa.Column("set_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("tenant_id", "device_id", "channel_key", name="pk_channel_flags"),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name="fk_channel_flags_tenant_id_tenants"
        ),
        sa.ForeignKeyConstraint(
            ["tenant_id", "device_id"],
            ["devices.tenant_id", "devices.id"],
            name="fk_channel_flags_tenant_id_device_id_devices",
        ),
        sa.CheckConstraint("state IN ('faulty', 'uncalibrated')", name="state"),
        sa.CheckConstraint("char_length(note) <= 500", name="note_length"),
    )
    enable_tenant_rls("channel_flags")


def downgrade() -> None:
    disable_tenant_rls("channel_flags")
    op.drop_table("channel_flags")
    disable_tenant_rls("changes")
    op.drop_table("changes")
