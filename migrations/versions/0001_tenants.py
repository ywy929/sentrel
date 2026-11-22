"""tenants, the set_updated_at() trigger function, and app-role grants

Revision ID: 0001
Revises:

Deploy: expand (migrate before code).
"""

import sqlalchemy as sa
from alembic import op

from migrations.rls import (
    add_updated_at_trigger,
    disable_tenant_rls,
    drop_updated_at_trigger,
    enable_tenant_rls,
)

revision = "0001"
down_revision = None
branch_labels = None
depends_on = None

APP_ROLE = "sentrel_app"
APP_PRIVILEGES = "SELECT, INSERT, UPDATE, DELETE"


def upgrade() -> None:
    op.execute(
        """
        CREATE FUNCTION set_updated_at() RETURNS trigger LANGUAGE plpgsql AS $$
        BEGIN
            NEW.updated_at = now();
            RETURN NEW;
        END;
        $$
        """
    )

    op.create_table(
        "tenants",
        sa.Column("id", sa.Uuid(), primary_key=True),
        sa.Column("slug", sa.Text(), nullable=False),
        sa.Column("name", sa.Text(), nullable=False),
        sa.Column(
            "created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column(
            "updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()
        ),
        sa.Column("deleted_at", sa.DateTime(timezone=True), nullable=True),
        sa.PrimaryKeyConstraint("id", name="pk_tenants"),
    )
    op.create_index(
        "uq_tenants_slug_live",
        "tenants",
        ["slug"],
        unique=True,
        postgresql_where=sa.text("deleted_at IS NULL"),
    )
    enable_tenant_rls("tenants", tenant_column="id")
    add_updated_at_trigger("tenants")

    # The app role gets DML on every table, now and later; never on alembic_version.
    op.execute(f"GRANT {APP_PRIVILEGES} ON ALL TABLES IN SCHEMA public TO {APP_ROLE}")
    op.execute(
        f"ALTER DEFAULT PRIVILEGES IN SCHEMA public GRANT {APP_PRIVILEGES} ON TABLES TO {APP_ROLE}"
    )
    op.execute(f"REVOKE ALL ON alembic_version FROM {APP_ROLE}")


def downgrade() -> None:
    op.execute(
        f"ALTER DEFAULT PRIVILEGES IN SCHEMA public "
        f"REVOKE {APP_PRIVILEGES} ON TABLES FROM {APP_ROLE}"
    )
    drop_updated_at_trigger("tenants")
    disable_tenant_rls("tenants")
    op.drop_index("uq_tenants_slug_live", table_name="tenants")
    op.drop_table("tenants")
    op.execute("DROP FUNCTION set_updated_at()")
