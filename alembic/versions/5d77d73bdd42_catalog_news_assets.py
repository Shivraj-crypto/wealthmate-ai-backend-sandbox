"""Add provider-aware market news, catalog associations, and request budgets."""

from alembic import op
import sqlalchemy as sa


revision = "5d77d73bdd42"
down_revision = "921b805fe46c"
branch_labels = None
depends_on = None


def upgrade():
    op.add_column("news", sa.Column("provider", sa.String(30), nullable=False, server_default="MASSIVE"))
    op.add_column("news", sa.Column("market", sa.String(10), nullable=False, server_default="US"))
    op.alter_column("news", "provider", server_default=None)
    op.alter_column("news", "market", server_default=None)
    op.drop_index("ix_news_external_id", table_name="news")
    op.create_unique_constraint("uq_news_provider_external_id", "news", ["provider", "external_id"])
    op.create_check_constraint("ck_news_market", "news", "market IN ('US', 'IN')")
    op.create_index(
        "ix_news_market_published_id", "news",
        ["market", sa.text("published_at DESC"), sa.text("id DESC")],
    )
    op.create_table(
        "news_assets",
        sa.Column("news_id", sa.Integer(), sa.ForeignKey("news.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("asset_id", sa.Integer(), sa.ForeignKey("assets.id", ondelete="CASCADE"), primary_key=True),
        sa.Column("sentiment", sa.String(20)),
        sa.Column("sentiment_reasoning", sa.Text()),
    )
    op.create_index("ix_news_assets_asset_id_news_id", "news_assets", ["asset_id", "news_id"])
    op.execute("""
        WITH mentions AS (
            SELECT link.news_id, stock.symbol AS ticker
            FROM news_stocks link JOIN stocks stock ON stock.id = link.stock_id
            UNION
            SELECT news.id, mention.ticker
            FROM news CROSS JOIN LATERAL json_array_elements_text(
                CASE WHEN json_typeof(news.tickers) = 'array' THEN news.tickers ELSE '[]'::json END
            ) AS mention(ticker)
        ), matches AS (
            SELECT mentions.news_id, min(asset.id) AS asset_id
            FROM mentions JOIN assets asset
              ON upper(replace(asset.symbol, '-', '.')) = upper(replace(trim(mentions.ticker), '-', '.'))
            WHERE asset.market = 'US' AND asset.category IN ('STOCK', 'ETF')
            GROUP BY mentions.news_id, upper(replace(trim(mentions.ticker), '-', '.'))
            HAVING count(DISTINCT asset.id) = 1
        )
        INSERT INTO news_assets (news_id, asset_id)
        SELECT news_id, asset_id FROM matches
        ON CONFLICT DO NOTHING
    """)
    op.create_table(
        "news_provider_requests",
        sa.Column("id", sa.BigInteger(), primary_key=True),
        sa.Column("provider", sa.String(30), nullable=False),
        sa.Column("requested_at", sa.DateTime(timezone=True), nullable=False),
    )
    op.create_index(
        "ix_news_provider_requests_provider_time", "news_provider_requests", ["provider", "requested_at"],
    )


def downgrade():
    op.drop_table("news_provider_requests")
    op.drop_table("news_assets")
    op.drop_index("ix_news_market_published_id", table_name="news")
    op.drop_constraint("ck_news_market", "news", type_="check")
    op.drop_constraint("uq_news_provider_external_id", "news", type_="unique")
    op.create_index("ix_news_external_id", "news", ["external_id"], unique=True)
    op.drop_column("news", "market")
    op.drop_column("news", "provider")
