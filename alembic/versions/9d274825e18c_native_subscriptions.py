"""Store verified native subscriptions in PostgreSQL."""

import sqlalchemy as sa
from alembic import op

revision = "9d274825e18c"
down_revision = "98b26f463ab2"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "native_subscriptions",
        sa.Column("platform", sa.String(10), primary_key=True),
        sa.Column("purchase_key", sa.String(64), primary_key=True),
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), nullable=False),
        sa.Column("store_reference", sa.Text(), nullable=False),
        sa.Column("product", sa.String(100), nullable=False),
        sa.Column("state", sa.String(32), nullable=False),
        sa.Column("expires_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("renews", sa.Boolean(), nullable=False),
        sa.Column("grants_access", sa.Boolean(), nullable=False),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("refresh_at", sa.DateTime(timezone=True), nullable=True),
    )
    op.create_index("ix_native_subscriptions_refresh", "native_subscriptions", ["refresh_at"])
    op.create_index("ix_native_subscriptions_user_id", "native_subscriptions", ["user_id"])


def downgrade():
    op.drop_table("native_subscriptions")

