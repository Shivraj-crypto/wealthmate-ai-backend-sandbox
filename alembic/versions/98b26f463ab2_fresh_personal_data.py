"""Store fresh account records, holdings, and prompt usage in PostgreSQL."""

import sqlalchemy as sa
from alembic import op
from sqlalchemy.dialects.postgresql import JSONB

revision = "98b26f463ab2"
down_revision = "f149c52a87d0"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "account_records",
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("collection", sa.String(20), primary_key=True),
        sa.Column("record_id", sa.String(128), primary_key=True),
        sa.Column("data", JSONB, nullable=False),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.CheckConstraint("collection IN ('chats','learning','notes','alerts')", name="ck_account_record_type"),
    )
    op.create_index("ix_account_records_history", "account_records", ["user_id", "collection", "updated_at"])
    op.create_table(
        "account_holdings",
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("asset_id", sa.Integer(), sa.ForeignKey("assets.id", ondelete="RESTRICT"), primary_key=True),
        sa.Column("quantity", sa.Numeric(28, 10), nullable=False),
        sa.Column("avg_price", sa.Numeric(28, 10), nullable=False),
        sa.Column("currency", sa.String(10), nullable=False),
        sa.CheckConstraint("quantity > 0 AND avg_price > 0", name="ck_account_holding_positive"),
    )
    op.create_table(
        "chat_prompt_usage",
        sa.Column("user_id", sa.Uuid(), sa.ForeignKey("users.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("window_start", sa.DateTime(timezone=True), nullable=False),
        sa.Column("count", sa.Integer(), nullable=False),
        sa.CheckConstraint("count >= 0", name="ck_chat_prompt_usage_nonnegative"),
    )


def downgrade():
    op.drop_table("chat_prompt_usage")
    op.drop_table("account_holdings")
    op.drop_table("account_records")
