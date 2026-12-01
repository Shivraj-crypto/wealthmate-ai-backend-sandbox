"""Store asset profiles and analyst coverage from the market data provider."""

from alembic import op
import sqlalchemy as sa


revision = "e8d13c697c20"
down_revision = "5d77d73bdd42"
branch_labels = None
depends_on = None


def upgrade():
    op.create_table(
        "asset_profiles",
        sa.Column("profile_id", sa.Integer(), primary_key=True),
        sa.Column("asset_id", sa.Integer(), sa.ForeignKey("assets.id", ondelete="CASCADE"), nullable=False, unique=True),
        sa.Column("provider_symbol", sa.String(150), nullable=False),
        sa.Column("description", sa.Text()),
        sa.Column("sector", sa.String(100)),
        sa.Column("industry", sa.String(150)),
        sa.Column("market_cap", sa.Numeric(28, 2)),
        sa.Column("trailing_pe", sa.Numeric(18, 6)),
        sa.Column("dividend_yield", sa.Numeric(18, 8)),
        sa.Column("recommendation_mean", sa.Numeric(4, 2)),
        sa.Column("recommendation_key", sa.String(24)),
        sa.Column("analyst_count", sa.Integer()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False),
    )


def downgrade():
    op.drop_table("asset_profiles")
