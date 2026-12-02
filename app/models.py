from app.database import Base
from sqlalchemy.dialects.postgresql import ARRAY, JSONB

from sqlalchemy import (
    BigInteger,
    Integer,
    String,
    Column,
    ForeignKey,
    Float,
    DateTime,
    UniqueConstraint,
    Uuid,
    Index,
    func,
    Text,
    JSON,
    Boolean,
    CheckConstraint,
    Date,
    Numeric,
    false,
    true,
    text,
)


# 1. MASTER ASSETS TABLE

class Asset(Base):
    __tablename__ = "assets"

    id = Column(Integer, primary_key=True)

    public_id = Column(String(160), nullable=False)
    symbol = Column(String(100), nullable=False)
    name = Column(String(200), nullable=False)

    category = Column(String(30), nullable=False)
    market = Column(String(10), nullable=False)
    exchange = Column(String(50), nullable=False, default="UNKNOWN", server_default="UNKNOWN")
    currency = Column(String(10), nullable=False)
    is_listed = Column(Boolean, nullable=False, server_default=true())

    current_price = Column(Numeric(28, 10))
    previous_close = Column(Numeric(28, 10))
    change_percent = Column(Numeric(12, 6))
    open = Column(Numeric(28, 10))
    high = Column(Numeric(28, 10))
    low = Column(Numeric(28, 10))
    volume = Column(Numeric(28, 8))
    week_52_high = Column(Numeric(28, 10))
    week_52_low = Column(Numeric(28, 10))
    market_state = Column(String(30))
    quote_status = Column(String(20), nullable=False, server_default="PENDING")
    quote_timestamp = Column(DateTime(timezone=True))
    ingested_at = Column(DateTime(timezone=True))

    created_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now()
    )

    updated_at = Column(
        DateTime(timezone=True),
        nullable=False,
        server_default=func.now(),
        onupdate=func.now()
    )

    __table_args__ = (
        UniqueConstraint(
            "symbol",
            "market",
            "exchange",
            name="unique_asset_symbol_market_exchange"
        ),
        Index("ix_assets_market_category", "market", "category"),
        UniqueConstraint("public_id", name="uq_assets_public_id"),
        Index("ix_assets_category", "category"),
        Index("ix_assets_quote_status", "quote_status"),
        CheckConstraint(
            "quote_status IN ('PENDING', 'AVAILABLE', 'STALE', 'ERROR', 'NOT_APPLICABLE')",
            name="ck_assets_quote_status",
        ),
        CheckConstraint(
            "quote_status NOT IN ('AVAILABLE', 'STALE') OR current_price IS NOT NULL",
            name="ck_assets_quote_price",
        ),
        CheckConstraint(
            "quote_status NOT IN ('PENDING', 'NOT_APPLICABLE') OR ("
            'current_price IS NULL AND previous_close IS NULL AND change_percent IS NULL AND '
            '"open" IS NULL AND high IS NULL AND low IS NULL AND volume IS NULL AND '
            'week_52_high IS NULL AND week_52_low IS NULL AND market_state IS NULL AND '
            'quote_timestamp IS NULL AND ingested_at IS NULL)',
            name="ck_assets_unquoted_fields",
        ),
        CheckConstraint(
            "upper(category) <> 'FNO_FAMILY' OR quote_status = 'NOT_APPLICABLE'",
            name="ck_assets_family_quote_status",
        ),
        CheckConstraint(
            "NOT (upper(category) IN ('FUTURE', 'OPTION') AND public_id LIKE 'FNO:%')",
            name="ck_assets_no_generated_fno_contracts",
        ),
    )


class User(Base):
    __tablename__ = "users"

    id = Column(Uuid, primary_key=True, server_default=text("gen_random_uuid()"))
    firebase_uid = Column(String(128), nullable=False, unique=True)
    email = Column(String(320), index=True)
    display_name = Column(String(150))
    photo_url = Column(Text)
    email_verified = Column(Boolean, nullable=False, server_default=false())
    is_active = Column(Boolean, nullable=False, server_default=true())
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    last_login_at = Column(DateTime(timezone=True))


class UserAssetBookmark(Base):
    __tablename__ = "user_asset_bookmarks"

    user_id = Column(Uuid, ForeignKey("users.id", ondelete="CASCADE"), primary_key=True)
    asset_id = Column(Integer, ForeignKey("assets.id", ondelete="CASCADE"), primary_key=True, index=True)
    position = Column(Integer, nullable=False)
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())

    __table_args__ = (UniqueConstraint("user_id", "position", name="uq_user_bookmark_position"),)


class AssetProfile(Base):
    __tablename__ = "asset_profiles"

    profile_id = Column(Integer, primary_key=True)
    asset_id = Column(Integer, ForeignKey("assets.id", ondelete="CASCADE"), nullable=False, unique=True)
    provider_symbol = Column(String(150), nullable=False)
    description = Column(Text)
    sector = Column(String(100))
    industry = Column(String(150))
    market_cap = Column(Numeric(28, 2))
    trailing_pe = Column(Numeric(18, 6))
    dividend_yield = Column(Numeric(18, 8))
    recommendation_mean = Column(Numeric(4, 2))
    recommendation_key = Column(String(24))
    analyst_count = Column(Integer)
    analyst_firms = Column(ARRAY(Text))
    analyst_firm_ratings = Column(JSONB(none_as_null=True))
    analyst_rating_breakdown = Column(JSONB(none_as_null=True))
    updated_at = Column(DateTime(timezone=True), nullable=False)


class AssetHistory(Base):
    __tablename__ = "history"

    history_id = Column(BigInteger, primary_key=True)
    asset_id = Column(Integer, ForeignKey("assets.id", ondelete="CASCADE"), nullable=False)
    recorded_at = Column(DateTime(timezone=True), nullable=False)
    session_date = Column(Date, nullable=False)
    interval = Column(String(10), nullable=False)
    provider = Column(String(30), nullable=False)
    open = Column(Numeric(28, 10))
    high = Column(Numeric(28, 10))
    low = Column(Numeric(28, 10))
    close = Column(Numeric(28, 10), nullable=False)
    adjusted_close = Column(Numeric(28, 10))
    volume = Column(Numeric(28, 8))
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    observed_at = Column(DateTime(timezone=True), nullable=False)
    provisional = Column(Boolean, nullable=False, server_default=false())

    __table_args__ = (
        UniqueConstraint("asset_id", "interval", "provider", "recorded_at", name="uq_history_series_timestamp"),
    )


class HistorySync(Base):
    __tablename__ = "history_sync"

    asset_id = Column(Integer, ForeignKey("assets.id", ondelete="CASCADE"), primary_key=True)
    provider = Column(String(30), primary_key=True)
    interval = Column(String(10), primary_key=True)
    provider_symbol = Column(String(150), nullable=False)
    checked_at = Column(DateTime(timezone=True), nullable=False)
    backfilled = Column(Boolean, nullable=False)


class AssetProviderSymbol(Base):
    __tablename__ = "asset_provider_symbols"

    id = Column(Integer, primary_key=True)
    asset_id = Column(Integer, ForeignKey("assets.id"), nullable=False)
    provider = Column(String(30), nullable=False)
    provider_symbol = Column(String(150), nullable=False)
    provider_market = Column(String(20), nullable=False, server_default="GLOBAL")
    provider_exchange = Column(String(50), nullable=False, server_default="UNKNOWN")
    is_primary = Column(Boolean, nullable=False, server_default=false())
    is_active = Column(Boolean, nullable=False, server_default=true())
    last_polled_session_close = Column(DateTime(timezone=True))
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now(),
    )

    __table_args__ = (
        UniqueConstraint(
            "provider", "provider_symbol", "provider_market", "provider_exchange",
            name="uq_asset_provider_identity",
        ),
        CheckConstraint("NOT is_primary OR is_active", name="ck_asset_provider_primary_active"),
        Index("ix_asset_provider_lookup", "asset_id", "provider", "is_active"),
        Index(
            "uq_asset_provider_active_primary",
            "asset_id",
            "provider",
            unique=True,
            postgresql_where=text("is_active AND is_primary"),
        ),
    )


class IngestionProviderState(Base):
    __tablename__ = "ingestion_provider_state"

    provider = Column(String(30), primary_key=True)
    paused_until = Column(DateTime(timezone=True))
    last_rate_limited_at = Column(DateTime(timezone=True))
    rate_limit_count = Column(BigInteger, nullable=False, server_default="0")
    backoff_seconds = Column(Integer, nullable=False, server_default="0")


class Bond(Base):
    __tablename__ = "bonds"

    bond_id = Column(Integer, primary_key=True)
    asset_id = Column(Integer, ForeignKey("assets.id"), nullable=False)
    yield_pct = Column(Numeric(12, 6))
    coupon_rate = Column(Numeric(12, 6))
    face_value = Column(Numeric(28, 10))
    issue_date = Column(Date)
    maturity_date = Column(Date)
    issuer = Column(String(150))
    bond_type = Column(String(50))
    credit_rating = Column(String(20))
    interest_frequency = Column(String(30))
    yield_as_of = Column(Date)
    updated_at = Column(
        DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now(),
    )

    __table_args__ = (UniqueConstraint("asset_id", name="uq_bonds_asset_id"),)


class FnoFamily(Base):
    __tablename__ = "fno_families"

    family_asset_id = Column(Integer, ForeignKey("assets.id"), primary_key=True)
    underlying_asset_id = Column(Integer, ForeignKey("assets.id"), index=True)
    reference_symbol = Column(String(150))
    reference_price = Column(Numeric(28, 10))
    reference_previous_close = Column(Numeric(28, 10))
    reference_open = Column(Numeric(28, 10))
    reference_day_high = Column(Numeric(28, 10))
    reference_day_low = Column(Numeric(28, 10))
    reference_volume = Column(Numeric(28, 8))
    reference_week_52_high = Column(Numeric(28, 10))
    reference_week_52_low = Column(Numeric(28, 10))
    reference_currency = Column(String(10))
    reference_quote_at = Column(DateTime(timezone=True))
    created_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now())
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())


class FnoContract(Base):
    __tablename__ = "fno_contracts"

    contract_id = Column(Integer, primary_key=True)
    asset_id = Column(Integer, ForeignKey("assets.id"), nullable=False)
    family_asset_id = Column(Integer, ForeignKey("fno_families.family_asset_id"), nullable=False)
    expiry_date = Column(Date, nullable=False)
    option_type = Column(String(10))
    strike_price = Column(Numeric(28, 10))
    lot_size = Column(Integer, nullable=False)
    contract_multiplier = Column(Numeric(18, 8))
    open_interest = Column(BigInteger)
    open_interest_change = Column(BigInteger)
    implied_volatility = Column(Numeric(12, 6))
    updated_at = Column(DateTime(timezone=True), nullable=False, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        UniqueConstraint("asset_id", name="uq_fno_contract_asset_id"),
        Index("ix_fno_contract_family_expiry", "family_asset_id", "expiry_date"),
    )


# 2. STOCKS

class Stock(Base):
    __tablename__ = "stocks"

    id = Column(Integer, primary_key=True)
    symbol = Column(String, unique=True, nullable=False, index=True)
    name = Column(String, nullable=False)
    currency = Column(String, nullable=False)
    market_state = Column(String)

    current_price = Column(Float, nullable=False)
    current_change_percent = Column(Float)
    price_updated_at = Column(DateTime, nullable=False)


# 3. HISTORICAL PRICES

class HistoricalPrice(Base):
    __tablename__ = "historical_prices"

    id = Column(Integer, primary_key=True)
    stock_id = Column(Integer, ForeignKey("stocks.id"), nullable=False, index=True)
    price = Column(Float, nullable=False)
    recorded_at = Column(DateTime(timezone=True), nullable=False, index=True)
    interval = Column(String, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "stock_id",
            "recorded_at",
            "interval",
            name="unique_stock_historical_price"
        ),
    )


# 4. NEWS

class News(Base):
    __tablename__ = "news"

    id = Column(Integer, primary_key=True)

    provider = Column(String(30), nullable=False)
    external_id = Column(String(128), nullable=False)
    market = Column(String(10), nullable=False)

    title = Column(Text, nullable=False)
    author = Column(String)
    description = Column(Text)

    article_url = Column(Text, nullable=False)
    image_url = Column(Text)

    publisher_name = Column(String)
    publisher_homepage_url = Column(Text)
    publisher_logo_url = Column(Text)
    publisher_favicon_url = Column(Text)

    published_at = Column(DateTime(timezone=True), nullable=False, index=True)
    fetched_at = Column(DateTime(timezone=True), nullable=False)

    tickers = Column(JSON, default=list)
    keywords = Column(JSON, default=list)
    insights = Column(JSON, default=list)


    __table_args__ = (
        UniqueConstraint("provider", "external_id", name="uq_news_provider_external_id"),
        CheckConstraint("market IN ('US', 'IN')", name="ck_news_market"),
        Index("ix_news_market_published_id", "market", published_at.desc(), id.desc()),
    )


class NewsAsset(Base):
    __tablename__ = "news_assets"

    news_id = Column(Integer, ForeignKey("news.id", ondelete="CASCADE"), primary_key=True)
    asset_id = Column(Integer, ForeignKey("assets.id", ondelete="CASCADE"), primary_key=True)
    sentiment = Column(String(20))
    sentiment_reasoning = Column(Text)

    __table_args__ = (Index("ix_news_assets_asset_id_news_id", "asset_id", "news_id"),)


class NewsProviderRequest(Base):
    __tablename__ = "news_provider_requests"

    id = Column(BigInteger, primary_key=True)
    provider = Column(String(30), nullable=False)
    requested_at = Column(DateTime(timezone=True), nullable=False)

    __table_args__ = (Index("ix_news_provider_requests_provider_time", "provider", "requested_at"),)


# 5. LEGACY NEWS STOCKS JUNCTION TABLE

class NewsStock(Base):
    __tablename__ = "news_stocks"

    news_id = Column(
        Integer,
        ForeignKey("news.id", ondelete="CASCADE"),
        primary_key=True
    )

    stock_id = Column(
        Integer,
        ForeignKey("stocks.id", ondelete="CASCADE"),
        primary_key=True
    )
