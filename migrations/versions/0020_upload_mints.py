"""upload mint counters

One row per device per minute counts the upload URLs minted, so the per-device rate limit
holds across API instances. Rows older than an hour are deleted as new ones are written.

Revision ID: 0020
Revises: 0019

Deploy: expand (migrate before code).
"""

import sqlalchemy as sa
from alembic import op

from migrations.rls import disable_tenant_rls, enable_tenant_rls

revision = "0020"
down_revision = "0019"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "upload_mints",
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("device_id", sa.Uuid(), nullable=False),
        sa.Column("minute", sa.DateTime(timezone=True), nullable=False),
        sa.Column("count", sa.Integer(), nullable=False),
        sa.PrimaryKeyConstraint("tenant_id", "device_id", "minute", name="pk_upload_mints"),
        sa.ForeignKeyConstraint(
            ["tenant_id", "device_id"],
            ["devices.tenant_id", "devices.id"],
            name="fk_upload_mints_tenant_id_device_id_devices",
        ),
    )
    op.create_index("ix_upload_mints_minute", "upload_mints", ["minute"])
    enable_tenant_rls("upload_mints")


def downgrade() -> None:
    disable_tenant_rls("upload_mints")
    op.drop_table("upload_mints")
