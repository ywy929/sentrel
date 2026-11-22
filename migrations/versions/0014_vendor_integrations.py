"""vendor integrations, vendor gateway linkage and pull markers, the feed_failure alarm kind

Gateways of kind ``vendor_cloud`` now require an integration. No production data has any:
the seed creates none, and until now nothing could pull from one. The migration therefore
fails loudly, naming the count, if a ``vendor_cloud`` gateway exists, rather than inventing
an integration for it; remove or recreate such gateways before upgrading. Soft-deleted ones
count too: the new check constraint holds for every row, deleted or not.

The downgrade deletes every ``feed_failure`` alarm, since the old kind check forbids them.

Revision ID: 0014
Revises: 0013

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

revision = "0014"
down_revision = "0013"
branch_labels = None
depends_on = None

OLD_KINDS = "'threshold', 'silence', 'gateway_silence'"
NEW_KINDS = "'threshold', 'silence', 'gateway_silence', 'feed_failure'"


def upgrade() -> None:
    # Forced RLS applies to the owner too; read every tenant's gateways for the guard below.
    op.execute("SELECT set_config('app.scope', 'system', true)")
    orphans = (
        op.get_bind()
        .execute(sa.text("SELECT count(*) FROM gateways WHERE kind = 'vendor_cloud'"))
        .scalar_one()
    )
    if orphans:
        raise RuntimeError(
            f"{orphans} vendor_cloud gateway(s) exist without an integration; "
            "delete them before migrating to 0014"
        )

    op.create_table(
        "vendor_integrations",
        sa.Column("id", sa.Uuid(), nullable=False),
        sa.Column("tenant_id", sa.Uuid(), nullable=False),
        sa.Column("vendor", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column("base_url", sa.Text(), nullable=False),
        sa.Column("credential_ref", sa.Text(), nullable=True),
        sa.Column(
            "pull_interval_seconds", sa.Integer(), nullable=False, server_default=sa.text("300")
        ),
        sa.Column("enabled", sa.Boolean(), nullable=False, server_default=sa.text("true")),
        sa.Column("status", sa.Text(), nullable=False, server_default=sa.text("'ok'")),
        sa.Column(
            "consecutive_auth_failures", sa.Integer(), nullable=False, server_default=sa.text("0")
        ),
        sa.Column("last_run_at", sa.DateTime(timezone=True), nullable=True),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_vendor_integrations"),
        sa.ForeignKeyConstraint(
            ["tenant_id"], ["tenants.id"], name="fk_vendor_integrations_tenant_id_tenants"
        ),
        sa.UniqueConstraint("tenant_id", "id", name="uq_vendor_integrations_tenant_id_id"),
        sa.CheckConstraint(
            "base_url ~ '^https?://' AND char_length(base_url) <= 300",
            name="base_url",
        ),
        sa.CheckConstraint(
            "credential_ref IS NULL OR credential_ref ~ '^[A-Z][A-Z0-9_]{2,63}$'",
            name="credential_ref",
        ),
        sa.CheckConstraint(
            "pull_interval_seconds BETWEEN 60 AND 3600",
            name="pull_interval_range",
        ),
        sa.CheckConstraint("status IN ('ok', 'auth_failed')", name="status"),
    )
    op.create_index("ix_vendor_integrations_tenant_id", "vendor_integrations", ["tenant_id"])
    op.create_index(
        "uq_vendor_integrations_tenant_id_name_live",
        "vendor_integrations",
        ["tenant_id", sa.text("lower(name)")],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    enable_tenant_rls("vendor_integrations")
    add_updated_at_trigger("vendor_integrations")

    op.add_column("gateways", sa.Column("integration_id", sa.Uuid(), nullable=True))
    op.add_column("gateways", sa.Column("pull_lease_until", sa.DateTime(timezone=True)))
    op.add_column("gateways", sa.Column("last_pulled_at", sa.DateTime(timezone=True)))
    op.add_column("gateways", sa.Column("last_pull_attempt_at", sa.DateTime(timezone=True)))
    op.add_column(
        "gateways",
        sa.Column(
            "consecutive_pull_failures", sa.Integer(), nullable=False, server_default=sa.text("0")
        ),
    )
    op.add_column("gateways", sa.Column("last_pull_error", postgresql.JSONB(), nullable=True))
    op.create_foreign_key(
        "fk_gateways_tenant_id_integration_id_vendor_integrations",
        "gateways",
        "vendor_integrations",
        ["tenant_id", "integration_id"],
        ["tenant_id", "id"],
    )
    op.create_check_constraint(
        op.f("ck_gateways_integration_iff_vendor_cloud"),
        "gateways",
        "(kind = 'vendor_cloud') = (integration_id IS NOT NULL)",
    )

    op.drop_constraint(op.f("ck_alarms_kind"), "alarms", type_="check")
    op.create_check_constraint(op.f("ck_alarms_kind"), "alarms", f"kind IN ({NEW_KINDS})")
    op.create_check_constraint(
        op.f("ck_alarms_gateway_kinds_have_gateway"),
        "alarms",
        "kind NOT IN ('gateway_silence', 'feed_failure') OR gateway_id IS NOT NULL",
    )


def downgrade() -> None:
    op.execute("SELECT set_config('app.scope', 'system', true)")
    op.execute("DELETE FROM alarms WHERE kind = 'feed_failure'")
    op.drop_constraint(op.f("ck_alarms_gateway_kinds_have_gateway"), "alarms", type_="check")
    op.drop_constraint(op.f("ck_alarms_kind"), "alarms", type_="check")
    op.create_check_constraint(op.f("ck_alarms_kind"), "alarms", f"kind IN ({OLD_KINDS})")

    op.drop_constraint(op.f("ck_gateways_integration_iff_vendor_cloud"), "gateways", type_="check")
    op.drop_constraint(
        "fk_gateways_tenant_id_integration_id_vendor_integrations", "gateways", type_="foreignkey"
    )
    for column in (
        "last_pull_error",
        "consecutive_pull_failures",
        "last_pull_attempt_at",
        "last_pulled_at",
        "pull_lease_until",
        "integration_id",
    ):
        op.drop_column("gateways", column)

    drop_updated_at_trigger("vendor_integrations")
    disable_tenant_rls("vendor_integrations")
    op.drop_index("uq_vendor_integrations_tenant_id_name_live", table_name="vendor_integrations")
    op.drop_index("ix_vendor_integrations_tenant_id", table_name="vendor_integrations")
    op.drop_table("vendor_integrations")
