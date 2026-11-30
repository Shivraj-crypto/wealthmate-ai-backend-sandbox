"""Track shared ingestion cooldowns and completed market close polls."""

from alembic import op
import sqlalchemy as sa


revision = "921b805fe46c"
down_revision = "c3a218db7ef4"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column(
        "asset_provider_symbols",
        sa.Column("last_polled_session_close", sa.DateTime(timezone=True)),
    )
    op.create_table(
        "ingestion_provider_state",
        sa.Column("provider", sa.String(30), primary_key=True),
        sa.Column("paused_until", sa.DateTime(timezone=True)),
        sa.Column("last_rate_limited_at", sa.DateTime(timezone=True)),
        sa.Column("rate_limit_count", sa.BigInteger(), nullable=False, server_default="0"),
        sa.Column("backoff_seconds", sa.Integer(), nullable=False, server_default="0"),
    )


def downgrade():
    op.drop_table("ingestion_provider_state")
    op.drop_column("asset_provider_symbols", "last_polled_session_close")
