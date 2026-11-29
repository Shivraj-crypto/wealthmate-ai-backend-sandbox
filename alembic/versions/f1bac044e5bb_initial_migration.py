"""initial migration

Revision ID: f1bac044e5bb
Revises: 
Create Date: 2026-10-01 19:24:17.138915

"""
from typing import Sequence, Union

from alembic import op
import sqlalchemy as sa


# revision identifiers, used by Alembic.
revision: str = 'f1bac044e5bb'
down_revision: Union[str, Sequence[str], None] = None
branch_labels: Union[str, Sequence[str], None] = None
depends_on: Union[str, Sequence[str], None] = None


def upgrade() -> None:
    # These tables originally came from create_all(). Keep existing installations
    # intact and create them on fresh databases before news_stocks references stocks.
    inspector = None if op.get_context().as_sql else sa.inspect(op.get_bind())
    if inspector is None or not inspector.has_table("stocks"):
        op.create_table(
            "stocks",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("symbol", sa.String(), nullable=False),
            sa.Column("name", sa.String(), nullable=False),
            sa.Column("currency", sa.String(), nullable=False),
            sa.Column("market_state", sa.String()),
            sa.Column("current_price", sa.Float(), nullable=False),
            sa.Column("current_change_percent", sa.Float()),
            sa.Column("price_updated_at", sa.DateTime(), nullable=False),
        )
        op.create_index("ix_stocks_symbol", "stocks", ["symbol"], unique=True)

    if inspector is None or not inspector.has_table("historical_prices"):
        op.create_table(
            "historical_prices",
            sa.Column("id", sa.Integer(), primary_key=True),
            sa.Column("stock_id", sa.Integer(), sa.ForeignKey("stocks.id"), nullable=False),
            sa.Column("price", sa.Float(), nullable=False),
            sa.Column("recorded_at", sa.DateTime(timezone=True), nullable=False),
            sa.Column("interval", sa.String(), nullable=False),
            sa.UniqueConstraint(
                "stock_id", "recorded_at", "interval", name="unique_stock_historical_price",
            ),
        )
        op.create_index("ix_historical_prices_stock_id", "historical_prices", ["stock_id"])
        op.create_index("ix_historical_prices_recorded_at", "historical_prices", ["recorded_at"])


def downgrade() -> None:
    # Keep legacy market data when removing the Alembic baseline.
    pass
