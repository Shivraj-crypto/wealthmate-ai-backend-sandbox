"""Add the catalog's derivative family and contract tables."""

import sqlalchemy as sa
from alembic import op


revision = "41b192bacd83"
down_revision = "0c2c795fb4de"
branch_labels = None
depends_on = None


def upgrade() -> None:
    op.create_table(
        "fno_families",
        sa.Column("family_asset_id", sa.Integer(), sa.ForeignKey("assets.id"), primary_key=True),
        sa.Column("underlying_asset_id", sa.Integer(), sa.ForeignKey("assets.id")),
        sa.Column("reference_symbol", sa.String(150)),
        sa.Column("reference_price", sa.Numeric(28, 10)),
        sa.Column("reference_currency", sa.String(10)),
        sa.Column("reference_quote_at", sa.DateTime(timezone=True)),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
    )
    op.create_index("ix_fno_families_underlying_asset_id", "fno_families", ["underlying_asset_id"])
    op.create_table(
        "fno_contracts",
        sa.Column("contract_id", sa.Integer(), primary_key=True),
        sa.Column("asset_id", sa.Integer(), sa.ForeignKey("assets.id"), nullable=False),
        sa.Column("family_asset_id", sa.Integer(), sa.ForeignKey("fno_families.family_asset_id"), nullable=False),
        sa.Column("expiry_date", sa.Date(), nullable=False),
        sa.Column("option_type", sa.String(10)),
        sa.Column("strike_price", sa.Numeric(28, 10)),
        sa.Column("lot_size", sa.Integer(), nullable=False),
        sa.Column("contract_multiplier", sa.Numeric(18, 8)),
        sa.Column("open_interest", sa.BigInteger()),
        sa.Column("open_interest_change", sa.BigInteger()),
        sa.Column("implied_volatility", sa.Numeric(12, 6)),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("asset_id", name="uq_fno_contract_asset_id"),
    )
    op.create_index("ix_fno_contract_family_expiry", "fno_contracts", ["family_asset_id", "expiry_date"])


def downgrade() -> None:
    op.drop_table("fno_contracts")
    op.drop_table("fno_families")
