"""Store catalog-wide chart history and history refresh checkpoints."""

import sqlalchemy as sa
from alembic import op


revision = "ed253c8b170f"
down_revision = "c183afbc9238"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "history",
        sa.Column("history_id", sa.BigInteger(), primary_key=True),
        sa.Column("asset_id", sa.Integer(), sa.ForeignKey("assets.id", ondelete="CASCADE"), nullable=False),
        sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("session_date", sa.Date(), nullable=False),
        sa.Column("interval", sa.String(10), nullable=False),
        sa.Column("provider", sa.String(30), nullable=False),
        sa.Column("open", sa.Numeric(28, 10)),
        sa.Column("high", sa.Numeric(28, 10)),
        sa.Column("low", sa.Numeric(28, 10)),
        sa.Column("close", sa.Numeric(28, 10), nullable=False),
        sa.Column("adjusted_close", sa.Numeric(28, 10)),
        sa.Column("volume", sa.Numeric(28, 8)),
        sa.Column("created_at", sa.DateTime(timezone=True), server_default=sa.func.now(), nullable=False),
        sa.Column("observed_at", sa.DateTime(timezone=True), nullable=False),
        sa.UniqueConstraint("asset_id", "interval", "provider", "recorded_at", name="uq_history_series_timestamp"),
    )
    op.create_table(
        "history_sync",
        sa.Column("asset_id", sa.Integer(), sa.ForeignKey("assets.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("provider", sa.String(30), primary_key=True),
        sa.Column("interval", sa.String(10), primary_key=True),
        sa.Column("provider_symbol", sa.String(150), nullable=False),
        sa.Column("checked_at", sa.DateTime(timezone=True), nullable=False),
        sa.Column("backfilled", sa.Boolean(), nullable=False),
    )


def downgrade():
    op.drop_table("history_sync")
    op.drop_table("history")
