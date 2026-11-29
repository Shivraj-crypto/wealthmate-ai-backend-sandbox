"""Extend the asset catalog and add provider mappings and bond details."""

from alembic import op
import sqlalchemy as sa


revision = "0c2c795fb4de"
down_revision = "fad04387bc90"
branch_labels = None
depends_on = None

QUOTE_COLUMNS = (
    sa.Column("current_price", sa.Numeric(28, 10)),
    sa.Column("previous_close", sa.Numeric(28, 10)),
    sa.Column("change_percent", sa.Numeric(12, 6)),
    sa.Column("open", sa.Numeric(28, 10)),
    sa.Column("high", sa.Numeric(28, 10)),
    sa.Column("low", sa.Numeric(28, 10)),
    sa.Column("volume", sa.Numeric(28, 8)),
    sa.Column("week_52_high", sa.Numeric(28, 10)),
    sa.Column("week_52_low", sa.Numeric(28, 10)),
    sa.Column("market_state", sa.String(30)),
    sa.Column("quote_timestamp", sa.DateTime(timezone=True)),
    sa.Column("ingested_at", sa.DateTime(timezone=True)),
)


def upgrade() -> None:
    op.add_column("assets", sa.Column("public_id", sa.String(160)))
    op.execute("UPDATE assets SET public_id = 'LEGACY:' || CAST(id AS varchar)")
    op.alter_column("assets", "public_id", existing_type=sa.String(160), nullable=False)
    op.create_unique_constraint("uq_assets_public_id", "assets", ["public_id"])
    op.alter_column("assets", "symbol", existing_type=sa.String(50), type_=sa.String(100))
    op.alter_column("assets", "exchange", existing_type=sa.String(50), server_default="UNKNOWN")

    for column in QUOTE_COLUMNS:
        op.add_column("assets", sa.Column(column.name, column.type))
    op.add_column(
        "assets",
        sa.Column("quote_status", sa.String(20), nullable=False, server_default="PENDING"),
    )
    op.execute("UPDATE assets SET quote_status = 'NOT_APPLICABLE' WHERE upper(category) = 'FNO_FAMILY'")
    op.create_check_constraint(
        "ck_assets_quote_status",
        "assets",
        "quote_status IN ('PENDING', 'AVAILABLE', 'STALE', 'ERROR', 'NOT_APPLICABLE')",
    )
    op.create_check_constraint(
        "ck_assets_quote_price",
        "assets",
        "quote_status NOT IN ('AVAILABLE', 'STALE') OR current_price IS NOT NULL",
    )
    op.create_check_constraint(
        "ck_assets_unquoted_fields",
        "assets",
        "quote_status NOT IN ('PENDING', 'NOT_APPLICABLE') OR ("
        + " AND ".join(f'"{column.name}" IS NULL' for column in QUOTE_COLUMNS)
        + ")",
    )
    op.create_check_constraint(
        "ck_assets_family_quote_status",
        "assets",
        "upper(category) <> 'FNO_FAMILY' OR quote_status = 'NOT_APPLICABLE'",
    )
    op.create_index("ix_assets_category", "assets", ["category"])
    op.create_index("ix_assets_quote_status", "assets", ["quote_status"])

    op.create_table(
        "asset_provider_symbols",
        sa.Column("id", sa.Integer(), primary_key=True),
        sa.Column("asset_id", sa.Integer(), sa.ForeignKey("assets.id"), nullable=False),
        sa.Column("provider", sa.String(30), nullable=False),
        sa.Column("provider_symbol", sa.String(150), nullable=False),
        sa.Column("provider_market", sa.String(20), nullable=False, server_default="GLOBAL"),
        sa.Column("provider_exchange", sa.String(50), nullable=False, server_default="UNKNOWN"),
        sa.Column("is_primary", sa.Boolean(), nullable=False, server_default=sa.false()),
        sa.Column("is_active", sa.Boolean(), nullable=False, server_default=sa.true()),
        sa.Column("created_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint(
            "provider", "provider_symbol", "provider_market", "provider_exchange",
            name="uq_asset_provider_identity",
        ),
        sa.CheckConstraint("NOT is_primary OR is_active", name="ck_asset_provider_primary_active"),
    )
    op.create_index(
        "ix_asset_provider_lookup", "asset_provider_symbols", ["asset_id", "provider", "is_active"],
    )
    op.create_index(
        "uq_asset_provider_active_primary",
        "asset_provider_symbols",
        ["asset_id", "provider"],
        unique=True,
        postgresql_where=sa.text("is_active AND is_primary"),
    )

    op.create_table(
        "bonds",
        sa.Column("bond_id", sa.Integer(), primary_key=True),
        sa.Column("asset_id", sa.Integer(), sa.ForeignKey("assets.id"), nullable=False),
        sa.Column("yield_pct", sa.Numeric(12, 6)),
        sa.Column("coupon_rate", sa.Numeric(12, 6)),
        sa.Column("face_value", sa.Numeric(28, 10)),
        sa.Column("issue_date", sa.Date()),
        sa.Column("maturity_date", sa.Date()),
        sa.Column("issuer", sa.String(150)),
        sa.Column("bond_type", sa.String(50)),
        sa.Column("credit_rating", sa.String(20)),
        sa.Column("interest_frequency", sa.String(30)),
        sa.Column("yield_as_of", sa.Date()),
        sa.Column("updated_at", sa.DateTime(timezone=True), nullable=False, server_default=sa.func.now()),
        sa.UniqueConstraint("asset_id", name="uq_bonds_asset_id"),
    )


def downgrade() -> None:
    op.drop_table("bonds")
    op.drop_table("asset_provider_symbols")
    op.drop_index("ix_assets_quote_status", table_name="assets")
    op.drop_index("ix_assets_category", table_name="assets")
    for constraint in (
        "ck_assets_family_quote_status",
        "ck_assets_unquoted_fields",
        "ck_assets_quote_price",
        "ck_assets_quote_status",
    ):
        op.drop_constraint(constraint, "assets", type_="check")
    op.drop_column("assets", "quote_status")
    for column in reversed(QUOTE_COLUMNS):
        op.drop_column("assets", column.name)
    op.alter_column("assets", "exchange", existing_type=sa.String(50), server_default=None)
    op.alter_column("assets", "symbol", existing_type=sa.String(100), type_=sa.String(50))
    op.drop_constraint("uq_assets_public_id", "assets", type_="unique")
    op.drop_column("assets", "public_id")
