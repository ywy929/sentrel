"""events

One row per event a device reported, never deleted. The id is derived from the event's
content, so a redelivery conflicts on the primary key and is ignored. ``site_id`` is the
device's site when the event arrived, kept for the filter.

Revision ID: 0021
Revises: 0020

Deploy: expand (migrate before code).
"""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects import postgresql

from migrations.rls import disable_tenant_rls, enable_tenant_rls

revision = "0021"
down_revision = "0020"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "events",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("device_id", sa.Uuid(), nullable=False),
        sa.Column("site_id", sa.Uuid(), nullable=False),
        sa.Column("type", sa.Text(), nullable=False),
        sa.Column("ts", sa.DateTime(timezone=True), nullable=False),
        sa.Column("body", postgresql.JSONB(), nullable=False),
        sa.Column("source", sa.Text(), nullable=False),
        sa.Column("received_at", sa.DateTime(timezone=True), nullable=False),
        sa.PrimaryKeyConstraint("tenant_id", "id", name="pk_events"),
        sa.ForeignKeyConstraint(["tenant_id"], ["tenants.id"], name="fk_events_tenant_id_tenants"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "device_id"],
            ["devices.tenant_id", "devices.id"],
            name="fk_events_tenant_id_device_id_devices",
        ),
        sa.CheckConstraint("source IN ('rest', 'broker', 'vendor')", name="source"),
        sa.CheckConstraint("jsonb_typeof(body) = 'object'", name="body_object"),
    )
    op.create_index(
        "ix_events_tenant_id_device_id_ts", "events", ["tenant_id", "device_id", sa.text("ts DESC")]
    )
    op.create_index(
        "ix_events_tenant_id_type_ts", "events", ["tenant_id", "type", sa.text("ts DESC")]
    )
    op.create_index(
        "ix_events_tenant_id_site_id_ts", "events", ["tenant_id", "site_id", sa.text("ts DESC")]
    )
    enable_tenant_rls("events")


def downgrade() -> None:
    disable_tenant_rls("events")
    op.drop_table("events")
